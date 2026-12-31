"""Keep subscription-owned Codex models off the paid api.openai.com route.

The ChatGPT Codex subscription catalog owns the unprefixed OpenAI GPT-6.x/5.6 slugs
(``gpt-6.3-astra``, ``gpt-6.2-sol``, ``gpt-6-sol``, ...). Those ids are served on the
subscription lane (``openai-codex`` → ``chatgpt.com/backend-api/codex``) and also exist on
the paid OpenAI API. A profile whose route drifts to ``provider: openai-api`` /
``https://api.openai.com/v1`` (config edit, persisted per-session override, resumed row)
therefore starts billing the API silently — the 2026-12-29 Astra burst (260 calls, 23.7M
prompt tokens, $98 in auto-recharges) happened that way. This module is the single policy:

* an unprefixed codex-subscription model pointed at the paid OpenAI API host is rewritten
  to the subscription runtime when the profile holds a usable ChatGPT Codex login;
* if Codex is configured but its credential cannot be resolved, the turn fails loudly
  (``AuthError``) instead of falling back to the paid API;
* with NO Codex login the paid route is the operator's configured route and is left alone;
* vendor-prefixed ids (``openai/gpt-6.3-astra``), custom proxy endpoints and every Claude /
  DeepSeek / other-provider route are never touched.
"""

from __future__ import annotations

import logging
from contextvars import ContextVar
from typing import Any, Optional

logger = logging.getLogger(__name__)

# Re-entry guard: the subscription lookup below resolves through resolve_runtime_provider,
# which calls back into this policy. Only the inner call sees True.
_GUARD_ACTIVE: ContextVar[bool] = ContextVar("_CODEX_SUBSCRIPTION_GUARD_ACTIVE", default=False)

_PAID_OPENAI_PROVIDERS = frozenset({"openai", "openai-api"})
_SUBSCRIBED_OPENAI_PROVIDER = "openai-codex"


def _bare_model(model: Optional[str]) -> str:
    """Unprefixed model slug with the Codex context-variant suffix removed, or ''."""
    name = str(model or "").strip()
    if not name or "/" in name or ":" in name:
        return ""
    return name.lower().removesuffix("-900k")


def is_codex_subscription_model(model: Optional[str]) -> bool:
    """True when *model* is an unprefixed id owned by the ChatGPT Codex subscription catalog."""
    bare = _bare_model(model)
    if not bare:
        return False
    from agent.reasoning_effort import is_astra_model, is_gpt62_model, is_gpt63_astra_model

    if is_astra_model(bare) or is_gpt62_model(bare) or is_gpt63_astra_model(bare):
        return True
    try:
        from hermes_cli.models import static_catalog

        owned = {m.lower().removesuffix("-900k") for m in static_catalog(_SUBSCRIBED_OPENAI_PROVIDER)}
    except Exception:
        owned = set()
    if bare in owned:
        return True
    # The account-discovered catalog (gpt-6.3-astra, gpt-6.2-sol, ...) lives in the profile's
    # cached provider catalog; read it quietly (disk only, no fetch).
    try:
        from hermes_cli.models import _load_provider_models_cache

        entry = (_load_provider_models_cache() or {}).get(_SUBSCRIBED_OPENAI_PROVIDER) or {}
        live = {str(m).lower().removesuffix("-900k") for m in (entry.get("models") or [])}
    except Exception:
        live = set()
    return bare in live


def targets_paid_openai_api(provider: Optional[str], base_url: Optional[str]) -> bool:
    """True when this (provider, base_url) pair bills the paid OpenAI API host.

    Custom providers are explicit operator routes and never matched; an openai-api provider
    pointed at a non-OpenAI proxy is not the paid OpenAI host either. An empty base_url on
    ``openai``/``openai-api`` falls through to api.openai.com, so it counts. A stale stored
    base_url that points the subscription provider itself at api.openai.com counts too.
    """
    from hermes_cli.providers import is_official_openai_host

    prov = str(provider or "").strip().lower()
    if prov.startswith("custom"):
        return False
    url = str(base_url or "").strip()
    official = bool(url) and is_official_openai_host(url)
    if prov in _PAID_OPENAI_PROVIDERS:
        return (not url) or official
    if prov in {_SUBSCRIBED_OPENAI_PROVIDER, "", "auto"}:
        return official
    return False


def codex_subscription_configured() -> bool:
    """True when the profile holds ANY ChatGPT Codex login credential (even if unusable right now)."""
    try:
        from hermes_cli.auth import get_auth_status

        status = get_auth_status(_SUBSCRIBED_OPENAI_PROVIDER) or {}
        if status.get("logged_in") or status.get("configured"):
            return True
    except Exception:
        pass
    try:
        from agent.credential_pool import load_pool

        return bool(load_pool(_SUBSCRIBED_OPENAI_PROVIDER).has_credentials())
    except Exception:
        return False


def _resolve_subscription_runtime(model: str) -> dict[str, Any]:
    from hermes_cli.runtime_provider import resolve_runtime_provider

    return resolve_runtime_provider(requested=_SUBSCRIBED_OPENAI_PROVIDER, target_model=model or None)


def apply_paid_openai_codex_guard(runtime: dict[str, Any], model: Optional[str]) -> dict[str, Any]:
    """Rewrite a paid OpenAI API runtime for a codex-subscription model to the subscription lane.

    Returns the runtime unchanged when the route is not the guard's concern (other provider,
    other model, or no ChatGPT Codex login at all). Raises ``AuthError`` when a Codex login is
    configured but cannot be resolved, so the turn fails loudly instead of billing the API.
    """
    if not isinstance(runtime, dict) or _GUARD_ACTIVE.get():
        return runtime
    if not targets_paid_openai_api(runtime.get("provider"), runtime.get("base_url")):
        return runtime
    if not is_codex_subscription_model(model):
        return runtime

    from hermes_cli.runtime_readiness import runtime_has_credentials

    token = _GUARD_ACTIVE.set(True)
    subscription: Optional[dict[str, Any]] = None
    sub_error: Optional[BaseException] = None
    try:
        try:
            subscription = _resolve_subscription_runtime(str(model))
        except Exception as exc:  # AuthError or a transport failure while refreshing the login
            sub_error = exc
    finally:
        _GUARD_ACTIVE.reset(token)

    if (
        isinstance(subscription, dict)
        and str(subscription.get("provider") or "").strip().lower() == _SUBSCRIBED_OPENAI_PROVIDER
        and runtime_has_credentials(subscription)
    ):
        logger.warning(
            "Refusing paid OpenAI API route for codex-subscription model '%s' (%s at %s); "
            "staying on the ChatGPT Codex subscription lane (provider=openai-codex base_url=%s)",
            model, runtime.get("provider"), runtime.get("base_url"), subscription.get("base_url"),
        )
        guarded = dict(subscription)
        guarded.setdefault("requested_provider", _SUBSCRIBED_OPENAI_PROVIDER)
        return guarded

    if codex_subscription_configured():
        from hermes_cli.auth import AuthError

        detail = str(sub_error) if sub_error else "no usable credential returned"
        raise AuthError(
            f"Model '{model}' belongs to the ChatGPT Codex subscription catalog and will not be routed "
            f"to the paid OpenAI API ({runtime.get('base_url') or 'api.openai.com'}). The profile has a "
            f"ChatGPT Codex login but it could not be resolved: {detail}. Run `hermes auth add openai-codex` "
            "to repair the login, or use an explicit custom provider if the paid API is intended.",
            provider=_SUBSCRIBED_OPENAI_PROVIDER,
            code="codex_paid_route_blocked",
        )

    # No ChatGPT Codex login exists: the paid OpenAI API key is the profile's configured route.
    return runtime


def guard_agent_route(
    *, provider: Optional[str], base_url: Optional[str], model: Optional[str],
) -> Optional[dict[str, str]]:
    """Final check before an agent builds its client: the endpoint it would call is not the
    paid OpenAI API host for a codex-subscription model while the profile can use the
    subscription lane. Returns replacement routing fields, or None when nothing changes."""
    if _GUARD_ACTIVE.get():
        return None
    if not targets_paid_openai_api(provider, base_url):
        return None
    if not is_codex_subscription_model(model):
        return None
    before_provider, before_url = str(provider or "").strip().lower(), str(base_url or "")
    guarded = apply_paid_openai_codex_guard(
        {"provider": provider, "base_url": base_url, "api_key": None, "api_mode": None},
        model,
    )
    after_provider = str(guarded.get("provider") or "").strip().lower()
    after_url = str(guarded.get("base_url") or "")
    if after_provider == before_provider and after_url == before_url:
        return None  # no subscription login; explicit paid route stays
    return {
        "provider": after_provider,
        "requested_provider": after_provider,
        "base_url": after_url,
        "api_key": guarded.get("api_key"),
        "api_mode": guarded.get("api_mode"),
        "credential_pool": guarded.get("credential_pool"),
    }
