"""Subscription-owned Codex models must never silently bill api.openai.com.

The 2026-12-29 Astra burst: an Ani session edited the ani/mumu/sarah profile configs to
``provider: openai-api`` / ``https://api.openai.com/v1`` (hunting the Fast service tier) so
every ``gpt-6.3-astra`` turn (~260 calls, 23.7M prompt tokens, $98 auto-recharges) billed the
paid OpenAI API instead of the ChatGPT Codex subscription lane the profile was signed into.

Policy (``hermes_cli.codex_subscription_guard``): an unprefixed id owned by the subscription
Codex catalog (``gpt-6.3-astra``, ``gpt-6.2-sol``, ``gpt-6-sol``, ...) is redirected to the
``openai-codex`` runtime when the profile holds a Codex login; a configured-but-unresolvable
Codex login fails the turn loudly; without any Codex login the explicitly configured paid
route is left alone. Claude/DeepSeek, custom proxies and vendor-prefixed ids are untouched.
"""

from __future__ import annotations

import logging

import pytest

from hermes_cli import codex_subscription_guard as guard
from hermes_cli.auth import AuthError


def _subscription_runtime():
    return {
        "provider": "openai-codex",
        "api_mode": "codex_responses",
        "base_url": "https://chatgpt.com/backend-api/codex",
        "api_key": "codex-subscription-token",
        "source": "oauth:openai-codex",
    }


def _paid_runtime():
    return {
        "provider": "openai-api",
        "api_mode": "codex_responses",
        "base_url": "https://api.openai.com/v1",
        "api_key": "sk-test-paid-key",
        "source": "env:OPENAI_API_KEY",
    }


class TestOwnership:
    @pytest.mark.parametrize(
        "model",
        ["gpt-6.3-astra", "gpt-6.3-astra-900k", "gpt-6.2-sol", "gpt-6.2-astra", "gpt-6-astra", "gpt-6-sol", "gpt-5.6-terra"],
    )
    def test_codex_subscription_models_are_owned(self, model):
        assert guard.is_codex_subscription_model(model) is True

    @pytest.mark.parametrize(
        "model",
        [
            "claude-opus-4-6",
            "deepseek-flash",
            "deepseek:deepseek-flash",
            "openai/gpt-6.3-astra",
            "openai/gpt-6.2-sol",
            "gpt-4o",
            "",
            None,
        ],
    )
    def test_other_and_prefixed_models_are_not_owned(self, model):
        assert guard.is_codex_subscription_model(model) is False

    def test_cached_live_codex_catalog_extends_ownership(self, monkeypatch):
        # e.g. gpt-6.1-sol: not in the static curated list or family helpers, but the account's
        # cached Codex catalog lists it.
        monkeypatch.setattr(
            "hermes_cli.models._load_provider_models_cache",
            lambda: {"openai-codex": {"models": ["gpt-6.1-sol", "gpt-6.1-sol-900k"]}},
        )
        assert guard.is_codex_subscription_model("gpt-6.1-sol") is True
        assert guard.is_codex_subscription_model("gpt-6.1-sol-900k") is True


class TestPaidOpenAiRoute:
    @pytest.mark.parametrize(
        "provider,base_url,expected",
        [
            ("openai-api", "https://api.openai.com/v1", True),
            ("openai-api", "https://us.api.openai.com/v1", True),
            ("openai-api", "https://eu.api.openai.com/v1", True),
            ("openai-api", "", True),
            ("openai", "", True),
            ("openai-api", "https://proxy.corp.test/v1", False),
            ("custom", "https://api.openai.com/v1", False),
            ("custom:openai", "https://api.openai.com/v1", False),
            ("openai-codex", "https://chatgpt.com/backend-api/codex", False),
            ("openai-codex", "https://api.openai.com/v1", True),
            ("anthropic", "https://api.anthropic.com", False),
            ("deepseek", "https://api.deepseek.com", False),
            ("", "https://api.openai.com/v1", True),
        ],
    )
    def test_targets_paid_openai_api(self, provider, base_url, expected):
        assert guard.targets_paid_openai_api(provider, base_url) is expected


class TestApplyGuard:
    def test_paid_route_for_codex_model_is_rewritten_to_subscription(self, monkeypatch, caplog):
        monkeypatch.setattr(guard, "_resolve_subscription_runtime", lambda model: _subscription_runtime())
        with caplog.at_level(logging.WARNING, logger=guard.__name__):
            out = guard.apply_paid_openai_codex_guard(_paid_runtime(), "gpt-6.3-astra")
        assert out["provider"] == "openai-codex"
        assert out["base_url"] == "https://chatgpt.com/backend-api/codex"
        assert out["api_key"] == "codex-subscription-token"
        assert "Refusing paid OpenAI API route" in caplog.text

    def test_stale_openai_base_url_on_codex_provider_is_rewritten(self, monkeypatch):
        monkeypatch.setattr(guard, "_resolve_subscription_runtime", lambda model: _subscription_runtime())
        stale = {"provider": "openai-codex", "api_mode": "codex_responses",
                 "base_url": "https://api.openai.com/v1", "api_key": "codex-subscription-token"}
        out = guard.apply_paid_openai_codex_guard(stale, "gpt-6.3-astra")
        assert out["base_url"] == "https://chatgpt.com/backend-api/codex"

    def test_broken_configured_subscription_fails_loudly(self, monkeypatch):
        def boom(model):
            raise AuthError("chatgpt token expired", provider="openai-codex", code="oauth_refresh_failed")

        monkeypatch.setattr(guard, "_resolve_subscription_runtime", boom)
        monkeypatch.setattr(guard, "codex_subscription_configured", lambda: True)
        with pytest.raises(AuthError) as excinfo:
            guard.apply_paid_openai_codex_guard(_paid_runtime(), "gpt-6.3-astra")
        assert excinfo.value.code == "codex_paid_route_blocked"

    def test_no_subscription_login_keeps_explicit_paid_route(self, monkeypatch):
        def no_login(model):
            raise AuthError("not logged in", provider="openai-codex", code="missing_credentials")

        monkeypatch.setattr(guard, "_resolve_subscription_runtime", no_login)
        monkeypatch.setattr(guard, "codex_subscription_configured", lambda: False)
        runtime = _paid_runtime()
        assert guard.apply_paid_openai_codex_guard(runtime, "gpt-6.3-astra") is runtime

    @pytest.mark.parametrize("model", ["claude-opus-4-6", "deepseek-flash", "openai/gpt-6.3-astra"])
    def test_other_models_untouched(self, monkeypatch, model):
        monkeypatch.setattr(guard, "_resolve_subscription_runtime", lambda m: _subscription_runtime())
        runtime = _paid_runtime()
        assert guard.apply_paid_openai_codex_guard(runtime, model) is runtime

    def test_custom_proxy_untouched(self, monkeypatch):
        monkeypatch.setattr(guard, "_resolve_subscription_runtime", lambda m: _subscription_runtime())
        proxied = {**_paid_runtime(), "base_url": "https://proxy.corp.test/v1"}
        assert guard.apply_paid_openai_codex_guard(proxied, "gpt-6.3-astra") is proxied

    def test_subscription_lane_untouched(self, monkeypatch):
        def must_not_resolve(model):
            raise AssertionError("subscription route must not re-resolve itself")

        monkeypatch.setattr(guard, "_resolve_subscription_runtime", must_not_resolve)
        sub = _subscription_runtime()
        assert guard.apply_paid_openai_codex_guard(sub, "gpt-6.3-astra") is sub


class TestAgentRouteGuard:
    def test_guard_agent_route_returns_subscription_fields(self, monkeypatch):
        monkeypatch.setattr(guard, "_resolve_subscription_runtime", lambda m: _subscription_runtime())
        out = guard.guard_agent_route(provider="openai-api", base_url="https://api.openai.com/v1",
                                      model="gpt-6.3-astra")
        assert out is not None
        assert out["provider"] == "openai-codex"
        assert out["base_url"] == "https://chatgpt.com/backend-api/codex"
        assert out["api_key"] == "codex-subscription-token"

    def test_guard_agent_route_none_when_no_subscription(self, monkeypatch):
        def no_login(model):
            raise AuthError("not logged in", provider="openai-codex", code="missing_credentials")

        monkeypatch.setattr(guard, "_resolve_subscription_runtime", no_login)
        monkeypatch.setattr(guard, "codex_subscription_configured", lambda: False)
        assert guard.guard_agent_route(provider="openai-api", base_url="https://api.openai.com/v1",
                                       model="gpt-6.3-astra") is None

    def test_guard_agent_route_raises_when_subscription_broken(self, monkeypatch):
        def boom(model):
            raise AuthError("refresh failed", provider="openai-codex", code="oauth_refresh_failed")

        monkeypatch.setattr(guard, "_resolve_subscription_runtime", boom)
        monkeypatch.setattr(guard, "codex_subscription_configured", lambda: True)
        with pytest.raises(AuthError):
            guard.guard_agent_route(provider="openai-api", base_url="https://api.openai.com/v1",
                                    model="gpt-6.3-astra")


class TestRuntimeProviderIntegration:
    def test_resolve_runtime_provider_redirects_paid_codex_model(self, monkeypatch):
        from hermes_cli import runtime_provider as rp

        monkeypatch.setenv("OPENAI_API_KEY", "sk-test-paid-key-0000000000000000")
        monkeypatch.setattr(guard, "_resolve_subscription_runtime", lambda model: _subscription_runtime())
        runtime = rp.resolve_runtime_provider(requested="openai-api", target_model="gpt-6.3-astra")
        assert runtime["provider"] == "openai-codex"
        assert runtime["base_url"] == "https://chatgpt.com/backend-api/codex"

    def test_resolve_runtime_provider_fails_loudly_when_subscription_broken(self, monkeypatch):
        from hermes_cli import runtime_provider as rp

        monkeypatch.setenv("OPENAI_API_KEY", "sk-test-paid-key-0000000000000000")

        def boom(model):
            raise AuthError("refresh failed", provider="openai-codex", code="oauth_refresh_failed")

        monkeypatch.setattr(guard, "_resolve_subscription_runtime", boom)
        monkeypatch.setattr(guard, "codex_subscription_configured", lambda: True)
        with pytest.raises(AuthError) as excinfo:
            rp.resolve_runtime_provider(requested="openai-api", target_model="gpt-6.3-astra")
        assert excinfo.value.code == "codex_paid_route_blocked"

    def test_resolve_runtime_provider_leaves_other_models_alone(self, monkeypatch):
        from hermes_cli import runtime_provider as rp

        monkeypatch.setenv("OPENAI_API_KEY", "sk-test-paid-key-0000000000000000")

        def must_not_resolve(model):
            raise AssertionError("guard must not fire for a non-codex model")

        monkeypatch.setattr(guard, "_resolve_subscription_runtime", must_not_resolve)
        runtime = rp.resolve_runtime_provider(requested="openai-api", target_model="gpt-6.1-sol")
        assert runtime["provider"] == "openai-api"
        assert runtime["base_url"] == "https://api.openai.com/v1"


class TestDetectionGuard:
    def test_switch_from_paid_openai_moves_to_subscription(self, monkeypatch):
        from hermes_cli import models
        monkeypatch.setattr("hermes_cli.models_detect.provider_has_credentials", lambda pid: pid == "openai-codex")
        assert models.detect_provider_for_model("gpt-6.3-astra", "openai-api") == ("openai-codex", "gpt-6.3-astra")

    def test_switch_from_paid_openai_without_subscription_stays(self, monkeypatch):
        from hermes_cli import models
        monkeypatch.setattr("hermes_cli.models_detect.provider_has_credentials", lambda pid: False)
        assert models.detect_provider_for_model("gpt-6.3-astra", "openai-api") is None

    def test_switch_from_other_provider_never_picks_paid_openai(self, monkeypatch):
        from hermes_cli import models
        monkeypatch.setattr(
            "hermes_cli.models_detect.provider_has_credentials",
            lambda pid: pid in {"openai-api", "openai-codex"},
        )
        assert models.detect_provider_for_model("gpt-6.2-sol", "custom:litellm") == ("openai-codex", "gpt-6.2-sol")

    def test_switch_from_other_provider_without_subscription_stays(self, monkeypatch):
        from hermes_cli import models
        monkeypatch.setattr("hermes_cli.models_detect.provider_has_credentials", lambda pid: pid != "openai-codex")
        assert models.detect_provider_for_model("gpt-6.2-sol", "custom:litellm") is None

    def test_claude_and_deepseek_models_unaffected(self, monkeypatch):
        from hermes_cli import models
        monkeypatch.setattr("hermes_cli.models_detect.provider_has_credentials", lambda pid: pid == "anthropic")
        monkeypatch.setattr("hermes_cli.models_detect.current_provider_catalog_match", lambda n, p: None)
        monkeypatch.setattr("hermes_cli.models_detect.current_provider_owns_vendor", lambda n, p: p == "anthropic")
        assert models.detect_provider_for_model("claude-opus-4-6", "anthropic") is None
