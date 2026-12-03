"""sophon-live reuses the GPT-Live client protocol against the local bridge, with its own base_url and no key."""
import json

from speech.voice import live as vl


def _cfg(monkeypatch, voice):
    monkeypatch.setattr(vl, "_voice_section", lambda: voice)


def test_mode_resolves_three_ways(monkeypatch):
    assert vl.voice_chat_mode({"voice_chat_mode": "sophon-live"}) == "sophon-live"
    assert vl.voice_chat_mode({"voice_chat_mode": "Sophon_Live"}) == "sophon-live"
    assert vl.voice_chat_mode({"voice_chat_mode": "gpt-live"}) == "gpt-live"
    assert vl.voice_chat_mode({}) == "chained"


def test_status_reports_each_engine_separately(monkeypatch):
    monkeypatch.setattr(vl, "_resolve_credentials", lambda live: (live.get("api_key", ""), live.get("base_url") or "https://x"))
    _cfg(monkeypatch, {"voice_chat_mode": "sophon-live", "gpt_live": {"api_key": "k"}, "sophon_live": {"base_url": "http://spark-c:8790/v1"}})
    s = vl.resolve_gpt_live_status()
    assert (s["mode"], s["available"], s["gpt_live_available"], s["sophon_live_available"]) == ("sophon-live", True, True, True)
    _cfg(monkeypatch, {"voice_chat_mode": "sophon-live", "gpt_live": {"api_key": "k"}, "sophon_live": {}})
    s = vl.resolve_gpt_live_status()
    assert s["available"] is False and s["gpt_live_available"] is True and "base_url" in s["reason"]


def test_sophon_session_posts_to_its_own_base_url_without_a_key(monkeypatch):
    monkeypatch.setattr(vl, "_resolve_credentials", lambda live: ("", str(live.get("base_url") or "").rstrip("/")))
    _cfg(monkeypatch, {"voice_chat_mode": "sophon-live", "gpt_live": {"base_url": "https://wrong"}, "sophon_live": {"base_url": "http://spark-c:8790/v1", "voice": "willow"}})
    seen = {}

    class R:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b'{"session": {"id": "s"}, "transport": {"type": "webrtc", "sdp": "a"}}'

    def fake_open(req, timeout=0):
        seen["url"], seen["auth"] = req.full_url, req.get_header("Authorization")
        seen["body"] = json.loads(req.data)
        return R()

    monkeypatch.setattr(vl.urllib.request, "urlopen", fake_open)
    out = vl.create_webrtc_session("v=0\r\n")
    assert seen["url"] == "http://spark-c:8790/v1/live/sessions" and seen["auth"] is None
    assert seen["body"]["transport"]["type"] == "webrtc" and out["session"]["id"] == "s"


def test_gpt_live_still_needs_its_key(monkeypatch):
    monkeypatch.setattr(vl, "_resolve_credentials", lambda live: ("", "https://x"))
    _cfg(monkeypatch, {"voice_chat_mode": "gpt-live", "gpt_live": {}})
    try:
        vl.create_webrtc_session("v=0\r\n")
    except ValueError as e:
        assert "OpenAI API key" in str(e)
    else:
        raise AssertionError("expected ValueError")


def test_each_engine_gets_its_own_persona(monkeypatch, tmp_path):
    gpt_file, sophon_file = tmp_path / "gpt.md", tmp_path / "sophon.md"
    gpt_file.write_text("GPT PERSONA")
    sophon_file.write_text("SOPHON PERSONA")
    voice = {"gpt_live": {"instructions_file": str(gpt_file)}, "sophon_live": {"instructions_file": str(sophon_file)}}

    _cfg(monkeypatch, {**voice, "voice_chat_mode": "gpt-live"})
    text = vl.live_instructions()
    assert "GPT PERSONA" in text and "SOPHON PERSONA" not in text and vl.LIVE_PERSONA in text

    _cfg(monkeypatch, {**voice, "voice_chat_mode": "sophon-live"})
    assert vl.live_instructions() == "SOPHON PERSONA"
