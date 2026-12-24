"""Regression: the aux main-agent-model fallback must stay on the live main runtime endpoint.

A gateway session whose selected route is a named custom provider (``model.provider:
custom:litellm``) publishes its live runtime as bare ``provider: custom`` plus the session's
``base_url``/``api_key`` and ``requested_provider: custom:litellm``. When the auxiliary
compression model times out, the last-resort main-agent fallback used to re-resolve bare
``custom`` through the ambient custom runtime (a DeepSeek-only endpoint) and sent the main
model there, producing HTTP 400:
``The supported API model names are deepseek-flash, deepseek-v4-pro, but you passed
openai:gpt-6.1-sol-high.``
The fallback must use the same endpoint/credential the live main turn uses.
"""

from unittest.mock import MagicMock, patch

import hermes_yaml as yaml
import pytest

import agent.auxiliary_client as ac

LITELLM_URL = "https://litellm.example.test/v1"
AMBIENT_URL = "https://deepseek-only.example.test/v1"
AUX_MODEL = "openai:gpt-6-luna"
MAIN_MODEL = "openai:gpt-6.1-sol-high"


class _AuxTimeout(Exception):
    """Stand-in for openai.APITimeoutError (the classifier keys on the class name)."""


_AuxTimeout.__name__ = "APITimeoutError"


def _profile_home(tmp_path, monkeypatch, *, with_litellm_entry: bool = True) -> None:
    home = tmp_path / ".hermes"
    home.mkdir()
    config = {
        "model": {
            "provider": "custom:litellm",
            "default": MAIN_MODEL,
            "base_url": LITELLM_URL,
        },
    }
    if with_litellm_entry:
        config["custom_providers"] = [{"name": "litellm", "base_url": LITELLM_URL}]
    (home / "config.yaml").write_text(yaml.safe_dump(config))
    monkeypatch.setenv("HERMES_HOME", str(home))


def _run_fallback(*, requested_provider: str, with_litellm_entry: bool):
    """Bind a live gateway-style main runtime and run the main-agent fallback after an aux timeout."""
    created: dict = {}

    def _capture_create(**kwargs):
        created.update(kwargs)
        return MagicMock()

    token = ac.set_runtime_main(
        "custom", MAIN_MODEL, requested_provider=requested_provider,
        base_url=LITELLM_URL, api_key="sk-litellm-SESSION", api_mode="chat_completions",
    )
    try:
        with patch.object(ac, "_resolve_custom_runtime",
                          return_value=(AMBIENT_URL, "sk-ambient-DEEPSEEK", None)), \
             patch.object(ac, "_create_openai_client", side_effect=_capture_create):
            client, model, label = ac._try_main_agent_model_fallback(
                "custom:litellm", task="compression", reason="request timed out",
                failed_model=AUX_MODEL, failed_base_url=LITELLM_URL,
            )
    finally:
        ac.reset_runtime_main(token)
    return client, model, label, created


def test_fallback_for_named_custom_runtime_uses_live_endpoint_not_ambient_custom(tmp_path, monkeypatch):
    """custom:litellm main runtime → fallback stays on the litellm URL with the session key."""
    _profile_home(tmp_path, monkeypatch, with_litellm_entry=True)

    client, model, label, created = _run_fallback(
        requested_provider="custom:litellm", with_litellm_entry=True)

    assert client is not None, "main-agent fallback did not resolve a client"
    assert model == MAIN_MODEL
    assert label == "main-agent(custom:litellm)"
    assert created.get("base_url", "").rstrip("/") == LITELLM_URL
    assert created.get("api_key") == "sk-litellm-SESSION"
    assert AMBIENT_URL not in str(created.get("base_url", ""))


@pytest.mark.parametrize("requested_provider", ["", "custom:unconfigured"])
def test_fallback_for_bare_custom_runtime_uses_live_base_url(tmp_path, monkeypatch, requested_provider):
    """No named entry to route by: the live runtime base_url/key still beat the ambient custom endpoint."""
    _profile_home(tmp_path, monkeypatch, with_litellm_entry=False)

    client, model, label, created = _run_fallback(
        requested_provider=requested_provider, with_litellm_entry=False)

    assert client is not None, "main-agent fallback did not resolve a client"
    assert model == MAIN_MODEL
    assert label == "main-agent(custom)"
    assert created.get("base_url", "").rstrip("/") == LITELLM_URL
    assert created.get("api_key") == "sk-litellm-SESSION"
    assert AMBIENT_URL not in str(created.get("base_url", ""))


def test_aux_timeout_in_call_llm_recovers_on_the_live_main_endpoint(tmp_path, monkeypatch):
    """End-to-end: a timed-out aux compression call retries on the main model at the litellm URL."""
    _profile_home(tmp_path, monkeypatch, with_litellm_entry=True)
    primary = MagicMock()
    primary.base_url = LITELLM_URL
    primary.chat.completions.create.side_effect = _AuxTimeout("Request timed out.")

    fallback = MagicMock()
    fallback.base_url = LITELLM_URL
    resp = MagicMock()
    resp.choices = [MagicMock()]
    resp.choices[0].message.content = "summary via main model"
    resp.choices[0].finish_reason = "stop"
    fallback.chat.completions.create.return_value = resp

    created: dict = {}

    def _capture_create(**kwargs):
        created.update(kwargs)
        return fallback

    token = ac.set_runtime_main(
        "custom", MAIN_MODEL, requested_provider="custom:litellm",
        base_url=LITELLM_URL, api_key="sk-litellm-SESSION", api_mode="chat_completions",
    )
    try:
        with patch.object(ac, "_resolve_task_provider_model",
                          return_value=("custom:litellm", AUX_MODEL, LITELLM_URL, "sk-aux-key", None)), \
             patch.object(ac, "_get_cached_client", return_value=(primary, AUX_MODEL)), \
             patch.object(ac, "_validate_llm_response", side_effect=lambda r, *a, **k: r), \
             patch.object(ac, "_try_configured_fallback_chain", return_value=(None, None, "")), \
             patch.object(ac, "_resolve_custom_runtime",
                          return_value=(AMBIENT_URL, "sk-ambient-DEEPSEEK", None)), \
             patch.object(ac, "_create_openai_client", side_effect=_capture_create):
            result = ac.call_llm(
                task="compression", messages=[{"role": "user", "content": "summarize this"}],
                timeout=30,
            )
    finally:
        ac.reset_runtime_main(token)

    assert result is resp, "the timeout fallback did not return the main-model response"
    assert primary.chat.completions.create.call_count == 1
    assert fallback.chat.completions.create.call_count == 1
    assert created.get("base_url", "").rstrip("/") == LITELLM_URL
    assert created.get("api_key") == "sk-litellm-SESSION"
    assert AMBIENT_URL not in str(created.get("base_url", ""))
