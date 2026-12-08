"""``voice.gpt_live.engines``: named GPT-Live-compatible servers a profile can switch between."""
import json

import pytest

from speech.voice import live as vl

BLOCK = {
    "api_key": "shared-key",
    "base_url": "https://api.openai.com/v1",
    "model": "gpt-live-1.1",
    "voice": "willow",
    "instructions_file": "/p/gpt.md",
    "engines": {
        "gpt": {"label": "GPT-Live"},
        "sophon": {"label": "Sophon", "base_url": "http://voice-host:8790/v1", "model": "sophon-realtime",
                   "voice": "chelsie", "instructions_file": "/p/sophon.md"},
    },
}


def _cfg(monkeypatch, **gpt_live):
    monkeypatch.setattr(vl, "_voice_section", lambda: {"voice_chat_mode": "gpt-live", "gpt_live": {**BLOCK, **gpt_live}})
    monkeypatch.setattr("tools.tool_backend_helpers.resolve_openai_audio_api_key", lambda: "")


def test_first_engine_is_the_default_and_keeps_the_shared_block(monkeypatch):
    _cfg(monkeypatch)
    section = vl._live_section()
    assert vl.selected_live_engine() == "gpt"
    assert (section["base_url"], section["model"], section["voice"], section["api_key"]) == (
        "https://api.openai.com/v1", "gpt-live-1.1", "willow", "shared-key")
    assert "engines" not in section and "label" not in section


def test_selected_engine_overrides_only_what_it_names(monkeypatch):
    _cfg(monkeypatch, engine="sophon")
    section = vl._live_section()
    assert (section["base_url"], section["model"], section["voice"], section["instructions_file"]) == (
        "http://voice-host:8790/v1", "sophon-realtime", "chelsie", "/p/sophon.md")
    assert section["api_key"] == "shared-key"


def test_unknown_selection_falls_back_to_the_first_engine(monkeypatch):
    _cfg(monkeypatch, engine="gone")
    assert vl.selected_live_engine() == "gpt"


def test_no_engines_is_the_plain_block(monkeypatch):
    monkeypatch.setattr(vl, "_voice_section", lambda: {"voice_chat_mode": "gpt-live", "gpt_live": {"model": "m", "voice": "v"}})
    assert vl.live_engines() == [] and vl.selected_live_engine() is None
    assert vl._live_section() == {"model": "m", "voice": "v"}


def test_status_lists_engines_and_the_selection(monkeypatch):
    _cfg(monkeypatch, engine="sophon")
    status = vl.resolve_gpt_live_status()
    assert status["engine"] == "sophon" and status["available"] is True
    assert status["engines"] == [{"id": "gpt", "label": "GPT-Live"}, {"id": "sophon", "label": "Sophon"}]
    assert status["model"] == "sophon-realtime" and status["voice"] == "chelsie"


def test_session_goes_to_the_selected_engine(monkeypatch):
    _cfg(monkeypatch, engine="sophon")
    seen = {}

    class R:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b'{"session": {"id": "s"}, "transport": {"type": "webrtc", "sdp": "a"}}'

    def fake_open(req, timeout=0):
        seen["url"], seen["auth"], seen["body"] = req.full_url, req.get_header("Authorization"), json.loads(req.data)
        return R()

    monkeypatch.setattr(vl.urllib.request, "urlopen", fake_open)
    vl.create_webrtc_session("v=0\r\n")
    assert seen["url"] == "http://voice-host:8790/v1/live/sessions"
    assert seen["auth"] == "Bearer shared-key"
    assert seen["body"]["session"]["model"] == "sophon-realtime"
    assert "/p/sophon.md" not in json.dumps(seen["body"])  # the file is read, never sent by name


@pytest.mark.parametrize("engines", [None, "x", ["a"], {"a": "not a dict"}])
def test_malformed_engines_are_ignored(monkeypatch, engines):
    _cfg(monkeypatch, engines=engines)
    assert vl.live_engines() == [] or all(e["id"] for e in vl.live_engines())
    assert vl._live_section()["model"] == "gpt-live-1.1" or vl.selected_live_engine() is not None
