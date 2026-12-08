"""A self-hosted GPT-Live-compatible server is just ``voice.gpt_live.base_url``; no OpenAI key is needed."""
import json

from speech.voice import live as vl


class _Resp:
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def read(self): return b'{"session": {"id": "s"}, "transport": {"type": "webrtc", "sdp": "a"}}'


def _cfg(monkeypatch, gpt_live):
    monkeypatch.setattr(vl, "_voice_section", lambda: {"voice_chat_mode": "gpt-live", "gpt_live": gpt_live})
    monkeypatch.setattr("tools.tool_backend_helpers.resolve_openai_audio_api_key", lambda: "")


def test_custom_base_url_needs_no_key_and_sends_no_authorization(monkeypatch):
    _cfg(monkeypatch, {"base_url": "http://voice-host:8790/v1"})
    seen = {}

    def fake_open(req, timeout=0):
        seen["url"], seen["auth"], seen["body"] = req.full_url, req.get_header("Authorization"), json.loads(req.data)
        return _Resp()

    monkeypatch.setattr(vl.urllib.request, "urlopen", fake_open)
    assert vl.resolve_gpt_live_status()["available"] is True
    assert vl.create_webrtc_session("v=0\r\n")["session"]["id"] == "s"
    assert seen["url"] == "http://voice-host:8790/v1/live/sessions" and seen["auth"] is None
    assert seen["body"]["transport"]["type"] == "webrtc"


def test_default_endpoint_still_requires_a_key(monkeypatch):
    _cfg(monkeypatch, {})
    assert vl.resolve_gpt_live_status()["available"] is False
    try:
        vl.create_webrtc_session("v=0\r\n")
    except ValueError as exc:
        assert "OpenAI API key" in str(exc)
    else:
        raise AssertionError("expected ValueError")
