"""The voice-live session endpoints own the chat session's voice lease.

``POST /api/audio/voice-live/session`` opens it (so a background completion that lands during the
call is spoken), ``POST …/session/close`` ends it at once (so the next turn is text again), and a
failed exchange never leaves one behind. A client that names no chat session keeps working exactly
as before: its lease opens on the first live-voice turn.
"""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from gateway import active_voice
from hermes_cli import web_server


@pytest.fixture(autouse=True)
def _fresh_registry():
    active_voice.reset()
    yield
    active_voice.reset()


@pytest.fixture
def client(_isolate_hermes_home):
    c = TestClient(web_server.app)
    c.headers[web_server._SESSION_HEADER_NAME] = web_server._SESSION_TOKEN
    return c


def _created(_sdp="", _history=None):
    return {"session": {"id": "sess_abc"}, "transport": {"type": "webrtc", "sdp": "v=0\r\nanswer"}}


def test_creating_a_session_leases_the_chat_session(client, monkeypatch):
    monkeypatch.setattr("speech.voice.live.create_webrtc_session", _created)

    resp = client.post("/api/audio/voice-live/session",
                       json={"sdp": "v=0\r\n", "session_id": "sid", "session_key": "session-key"})

    assert resp.status_code == 200 and resp.json()["ok"] is True
    assert active_voice.is_active("sid", "session-key") is True
    assert active_voice.notification_turn_mode("sid").mode == "voice"


def test_closing_the_session_ends_the_lease(client, monkeypatch):
    monkeypatch.setattr("speech.voice.live.create_webrtc_session", _created)
    client.post("/api/audio/voice-live/session", json={"sdp": "v=0\r\n", "session_id": "sid"})
    assert active_voice.is_active("sid") is True

    resp = client.post("/api/audio/voice-live/session/close", json={"session_id": "sid"})

    assert resp.status_code == 200 and resp.json() == {"ok": True, "closed": 1}
    assert active_voice.is_active("sid") is False
    assert active_voice.notification_turn_mode("sid") is None
    # Idempotent: a second close (the renderer's teardown can run twice) is a no-op.
    assert client.post("/api/audio/voice-live/session/close", json={"session_id": "sid"}).json()["closed"] == 0


def test_a_failed_exchange_leaves_no_lease(client, monkeypatch):
    """A vendor refusal means no microphone is open, so nothing may be spoken afterwards."""

    def _boom(_sdp="", _history=None):
        raise RuntimeError("GPT-Live session creation failed (400): bad SDP")

    monkeypatch.setattr("speech.voice.live.create_webrtc_session", _boom)

    resp = client.post("/api/audio/voice-live/session", json={"sdp": "v=0\r\n", "session_id": "sid"})

    assert resp.status_code == 502
    assert active_voice.is_active("sid") is False


def test_a_client_that_names_no_session_still_works(client, monkeypatch):
    """Today's renderer sends only ``voice_active``: the create call must not error, and the lease
    is not left keyed on anything (a wildcard lease would speak every session)."""
    monkeypatch.setattr("speech.voice.live.create_webrtc_session", _created)

    resp = client.post("/api/audio/voice-live/session", json={"sdp": "v=0\r\n", "voice_active": True,
                                                              "history": []})

    assert resp.status_code == 200
    assert active_voice.notification_turn_mode("sid") is None
    assert active_voice.is_active("") is False


def test_the_close_endpoint_accepts_an_empty_body(client):
    """Teardown paths can be terse: an empty close must not 422 and must not raise."""
    resp = client.post("/api/audio/voice-live/session/close", json={})

    assert resp.status_code == 200 and resp.json()["ok"] is True


def test_a_voice_client_reconnect_reschedules_the_pending_local_turn(client, monkeypatch):
    """§7.3 Change 3: a boot-scheduled text turn is spoken once the microphone is back.

    The endpoint re-calls ``_schedule_resume_pending_sessions`` for the LOCAL platform only, so the
    still-pending turn on this voice session is picked up on reconnect (and a pending turn on
    another platform is not).
    """
    from gateway.config import Platform

    monkeypatch.setattr("speech.voice.live.create_webrtc_session", _created)
    calls = []

    class _Runner:
        def _schedule_resume_pending_sessions(self, platform=None):
            calls.append(platform)
            return 1

    client.app.state.gateway_runner = _Runner()
    try:
        resp = client.post("/api/audio/voice-live/session",
                           json={"sdp": "v=0\r\n", "session_id": "sid", "session_key": "session-key"})
    finally:
        client.app.state.gateway_runner = None

    assert resp.status_code == 200
    assert calls == [Platform.LOCAL]


def test_a_failed_reschedule_never_fails_the_voice_session(client, monkeypatch):
    """A resume-scheduling failure is swallowed: the microphone still comes up."""
    monkeypatch.setattr("speech.voice.live.create_webrtc_session", _created)

    class _Runner:
        def _schedule_resume_pending_sessions(self, platform=None):
            raise RuntimeError("session store unavailable")

    client.app.state.gateway_runner = _Runner()
    try:
        resp = client.post("/api/audio/voice-live/session", json={"sdp": "v=0\r\n", "session_id": "sid"})
    finally:
        client.app.state.gateway_runner = None

    assert resp.status_code == 200 and resp.json()["ok"] is True
