"""``config.set voice.gpt_live.engine`` accepts only an engine the profile configures."""
import pytest

from gateway import session_tui_config as stc


def _cfg():
    return {"voice": {"gpt_live": {"model": "m", "engines": {"gpt": {"label": "GPT-Live"}, "sophon": {"label": "Sophon"}}}}}


def test_a_configured_engine_is_written():
    cfg = _cfg()
    result, written = stc._set_profile_leaf(cfg, "voice.gpt_live.engine", " sophon ")
    assert result == {"value": "sophon"} and written == ("voice.gpt_live.engine",)
    assert cfg["voice"]["gpt_live"]["engine"] == "sophon"
    assert cfg["voice"]["gpt_live"]["engines"].keys() == {"gpt", "sophon"}


@pytest.mark.parametrize("value", ["", None, "nope", "GPT"])
def test_an_unknown_engine_is_refused_and_nothing_is_written(value):
    cfg = _cfg()
    with pytest.raises(stc.AuthorityRefusal):
        stc._set_profile_leaf(cfg, "voice.gpt_live.engine", value)
    assert "engine" not in cfg["voice"]["gpt_live"]


def test_a_profile_without_engines_refuses():
    cfg = {"voice": {"gpt_live": {"model": "m"}}}
    with pytest.raises(stc.AuthorityRefusal):
        stc._set_profile_leaf(cfg, "voice.gpt_live.engine", "sophon")
