"""GPT-Live voice chat mode: the full-duplex voice frontend that delegates to Hermes.

The live voice model owns the microphone and speaker and has no tools; every real
request is delegated to Hermes as a normal turn on the open session. Two contracts
matter and are pinned here:

* the gateway never hands the OpenAI key to the renderer — ``POST /v1/live/sessions``
  is performed server-side from the renderer's SDP offer, with the session pinned to
  client delegation so Hermes (any model) is the backend;
* a turn submitted from the live voice surface carries the spoken-delegation note on
  the MODEL INPUT only (the byte-stable system prompt is untouched), exactly like the
  HUD note it sits beside.
"""

import json
import threading
import types

import pytest

from speech.voice import live as voice_live
from speech.voice.live_policy import VOICE_LIVE_TURN_NOTE
from tui_gateway import server


def _session(**extra):
    return {
        "agent": types.SimpleNamespace(valid_tool_names=set()),
        "session_key": "session-key",
        "history": [],
        "history_lock": threading.Lock(),
        "history_version": 0,
        "running": True,
        "transport": None,
        "attached_images": [],
        **extra,
    }


class TestSessionCreation:
    def test_client_delegation_and_key_stay_server_side(self, monkeypatch):
        """Whatever the renderer sends, the vendor request pins ``delegation.type == client``
        (Hermes is the backend) and authenticates with the resolved key; the client only ever
        sees the vendor answer."""
        captured = {}

        class _Resp:
            def __init__(self, body):
                self._body = body

            def read(self):
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(req, timeout=0):
            captured["url"] = req.full_url
            captured["auth"] = req.get_header("Authorization")
            captured["body"] = json.loads(req.data)
            return _Resp(json.dumps({"session": {"id": "live_x"}, "transport": {"type": "webrtc", "sdp": "answer"}}).encode())

        monkeypatch.setattr(voice_live, "open_credentialed_url", fake_urlopen)
        monkeypatch.setattr(voice_live, "_live_section", lambda voice=None: {"voice": "willow", "instructions": "Speak Spanish."})
        monkeypatch.setattr(voice_live, "_chatgpt_sign_in", lambda _read_only: None)
        monkeypatch.setattr(voice_live, "_api_key", lambda live: voice_live.LiveCredential(
            "sk-test", "https://api.example/v1", "api_key", voice_live.SOURCE_API_KEY))

        result = voice_live.create_webrtc_session("v=0 offer", history=[{"type": "message", "role": "user", "content": []}])

        assert result["transport"]["sdp"] == "answer"
        assert captured["url"] == "https://api.example/v1/live/sessions"
        assert captured["auth"] == "Bearer sk-test"
        session = captured["body"]["session"]
        assert session["delegation"] == {
            "type": "client", "acknowledgement_delay_ms": voice_live.ACKNOWLEDGEMENT_DELAY_MS}
        assert 0 <= voice_live.ACKNOWLEDGEMENT_DELAY_MS <= 800, "GPT-Live rejects acknowledgement_delay_ms above 800 with a 400"
        assert session["audio"]["output"]["voice"] == "willow"
        assert session["instructions"].endswith("Speak Spanish.")
        assert session["input"][0]["role"] == "user"
        assert captured["body"]["transport"] == {"type": "webrtc", "sdp": "v=0 offer"}
        assert "sk-test" not in json.dumps(result)

    def test_missing_key_refuses_before_any_network(self, monkeypatch):
        monkeypatch.setattr(voice_live, "_chatgpt_sign_in", lambda _read_only: None)
        monkeypatch.setattr(voice_live, "_api_key", lambda live: None)
        monkeypatch.setattr(voice_live, "open_credentialed_url", lambda *a, **k: pytest.fail("must not call the vendor"))

        with pytest.raises(ValueError):
            voice_live.create_webrtc_session("v=0 offer")
        assert voice_live.gpt_live_status({})["available"] is False


class TestProgressWordsAreEarned:
    """Doctrine 48: the voice may not claim progress on its own. Only the app's labelled event counts."""

    FORBIDDEN_CLAIMS = ("on it", "working", "still on it", "checking", "loading", "waiting",
                        "one moment", "just a moment", "let me check", "i'll take a look",
                        "hang on", "taking a bit longer")

    def test_base_prompt_forbids_every_soft_progress_claim_and_names_the_only_signal(self):
        text = voice_live.LIVE_PERSONA.lower()
        for phrase in self.FORBIDDEN_CLAIMS:
            assert phrase in text, f"the base prompt must name {phrase!r} as a forbidden claim"
        assert "[progress]" in text
        assert "say only \"got it.\"" in text
        assert "say briefly that you are checking" not in text, "the old instruction told the voice to claim progress"

    def test_base_prompt_stays_short_for_the_live_models_small_window(self):
        assert len(voice_live.LIVE_PERSONA) < 2600


class TestVoiceLiveTurnNote:
    @pytest.fixture
    def busy_session(self):
        session = _session()
        server._sessions["sid"] = session
        yield session
        server._sessions.pop("sid", None)

    def _submit(self, rid, **params):
        return server._methods["prompt.submit"](
            rid, {"session_id": "sid", "text": "what's the weather", "queued": True, **params})

    def _queued_mode(self, session):
        """This submit's own committed mode, from the envelope it queued (never a session field)."""
        from gateway.session_surface import turn_mode_from_committed
        return turn_mode_from_committed(session.get("queued_prompt", {}).get("mode_v1"))

    def test_live_surface_is_recorded_on_the_turn_and_noted_with_spoken_context(self, busy_session):
        """The persisted row is the user's words; the transcript window reaches the model only."""
        self._submit("r1", surface="voice-live",
                     voice_context="Voice assistant: Hi\nUser: what's the weather")

        mode = self._queued_mode(busy_session)
        assert mode.mode == "voice"
        assert busy_session["client_surface"] == "voice-live"
        assert "User: what's the weather" in busy_session["voice_live_context"]
        # The release keeps latest-submit metadata, but a later submit must not rewrite this turn.
        busy_session.update(client_surface="", voice_live_context="User: unrelated later message")
        mode = self._queued_mode(busy_session)
        assert "unrelated later message" not in mode.voice_context
        note = server._hud_surface_note(mode, busy_session["agent"])
        assert note.startswith(VOICE_LIVE_TURN_NOTE)
        assert "User: what's the weather" in note

    @pytest.mark.parametrize("sent, hud", [
        ({"surface": "voice-live", "hud_origin": True}, True), ({"surface": "voice-live"}, False),
        ({"surface": "hud"}, True), ({"hud_origin": True}, False)])
    def test_only_a_request_spoken_or_typed_in_the_hud_is_a_hud_turn(self, busy_session, sent, hud):
        server._methods["prompt.submit"]("r1", {"session_id": "sid", "text": "x", "queued": True, **sent})
        assert bool(busy_session["queued_prompt"].get("_hud_turn")) is hud

    def test_turn_note_carries_the_reply_contract_for_every_profile(self):
        """One contract text for all profiles: the directives, the delimiter, the read-only rule."""
        note = voice_live.voice_live_turn_note("User: check journey 12")
        for needle in ("DONE:", "FAILED:", "NOT CONFIRMED:", "---", "read: change nothing"):
            assert needle in note
        assert note.startswith(voice_live.VOICE_LIVE_TURN_NOTE)

    def test_voice_context_ignored_off_the_live_surface(self, busy_session):
        self._submit("r1", voice_context="User: smuggled")

        mode = self._queued_mode(busy_session)
        assert mode.mode == "text" and mode.voice_context == ""
        assert server._hud_surface_note(mode, busy_session["agent"]) == ""

    def test_plain_window_submit_after_a_live_one_is_text(self, busy_session):
        self._submit("r1", surface="voice-live")
        busy_session.pop("queued_prompt", None)
        self._submit("r2")

        mode = self._queued_mode(busy_session)
        assert mode.mode == "text"
        assert server._hud_surface_note(mode, busy_session["agent"]) == ""
