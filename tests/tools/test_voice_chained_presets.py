"""``voice.chained_presets``: named speech-to-text + text-to-speech pairs, shown beside the live engines."""
import pytest

from gateway import session_tui_config as stc
from speech.voice import live as vl

PRESETS = {
    "free": {"label": "Local + Edge", "stt": {"provider": "local"}, "tts": {"provider": "edge"}},
    "eleven": {"label": "ElevenLabs", "stt": {"provider": "elevenlabs", "model_id": "scribe_v2"},
               "tts": {"provider": "elevenlabs", "voice_id": "abc12345", "model_id": "eleven_flash_v2_5"}},
}


def _voice(**extra):
    return {"voice_chat_mode": "chained", "chained_presets": PRESETS, **extra}


def test_presets_list_in_order_and_default_to_the_first():
    voice = _voice()
    assert [p["id"] for p in vl.chained_presets(voice)] == ["free", "eleven"]
    assert vl.selected_chained_preset(voice) == "free"
    assert vl.selected_chained_preset(_voice(chained_preset="eleven")) == "eleven"
    assert vl.selected_chained_preset(_voice(chained_preset="gone")) == "free"


def test_no_presets_means_the_profiles_own_settings():
    assert vl.chained_presets({}) == [] and vl.selected_chained_preset({}) is None


def test_a_preset_whose_provider_has_no_key_is_listed_but_unavailable(monkeypatch):
    monkeypatch.setattr("tools.tool_backend_helpers.resolve_provider_secret", lambda env, provider, *a, **k: "")
    rows = {r["id"]: r for r in vl.chained_rows(_voice())}
    assert rows["free"]["available"] is True and rows["free"]["reason"] is None
    assert rows["eleven"]["available"] is False and "ELEVENLABS_API_KEY" in rows["eleven"]["reason"]


def test_a_preset_with_its_key_is_available(monkeypatch):
    monkeypatch.setattr("tools.tool_backend_helpers.resolve_provider_secret", lambda env, provider, *a, **k: "k")
    assert all(r["available"] for r in vl.chained_rows(_voice()))


def test_status_carries_the_rows(monkeypatch):
    monkeypatch.setattr(vl, "_voice_section", lambda: _voice(gpt_live={"base_url": "http://x/v1"}))
    monkeypatch.setattr("tools.tool_backend_helpers.resolve_provider_secret", lambda *a, **k: "k")
    status = vl.resolve_gpt_live_status()
    assert [r["id"] for r in status["chained"]] == ["free", "eleven"] and status["chained_preset"] == "free"


def test_picking_a_preset_writes_the_providers_and_keeps_the_rest():
    cfg = {"voice": _voice(), "tts": {"provider": "edge", "edge": {"voice": "keep"}}, "stt": {"provider": "local"}}
    result, written = stc._set_profile_leaf(cfg, "voice.chained_preset", "eleven")
    assert result == {"value": "eleven"}
    assert cfg["tts"]["provider"] == "elevenlabs" and cfg["stt"]["provider"] == "elevenlabs"
    assert cfg["tts"]["elevenlabs"] == {"voice_id": "abc12345", "model_id": "eleven_flash_v2_5"}
    assert cfg["stt"]["elevenlabs"] == {"model_id": "scribe_v2"}
    assert cfg["tts"]["edge"] == {"voice": "keep"} and cfg["voice"]["chained_preset"] == "eleven"
    assert set(written) == {"voice.chained_preset", "tts.provider", "stt.provider"}


@pytest.mark.parametrize("value", ["", None, "nope", "ELEVEN"])
def test_an_unknown_preset_is_refused_and_nothing_is_written(value):
    cfg = {"voice": _voice(), "tts": {"provider": "edge"}}
    with pytest.raises(stc.AuthorityRefusal):
        stc._set_profile_leaf(cfg, "voice.chained_preset", value)
    assert cfg["tts"] == {"provider": "edge"} and "chained_preset" not in cfg["voice"]


def test_a_profile_without_presets_refuses():
    with pytest.raises(stc.AuthorityRefusal):
        stc._set_profile_leaf({"voice": {}}, "voice.chained_preset", "eleven")
