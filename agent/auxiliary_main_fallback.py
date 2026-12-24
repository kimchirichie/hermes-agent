"""Main-agent-model fallback routing for auxiliary calls.

Kept beside ``auxiliary_client`` rather than inside it: the shared main-route override helper
and the last-resort fallback body do not grow that module past its code-health line budget.
Every name it touches is read from ``agent.auxiliary_client`` at call time, so monkeypatching
the client module (tests, credential swap) applies here too.
"""
from __future__ import annotations

import contextlib
from typing import Any, Optional


def _auxiliary_client():
    from agent import auxiliary_client

    return auxiliary_client


def _main_route_override_args(
    main_provider: str, runtime_base_url: str, runtime_api_key: Any,
) -> tuple[str, Optional[str], Any]:
    """``(provider, explicit_base_url, explicit_api_key)`` for a call onto the live main runtime.

    Shared by the auto route and the main-agent-model fallback so both send the main model to the
    endpoint and credential the live main turn actually uses: a bare ``custom`` runtime keeps its
    session base_url + key instead of re-resolving the ambient ``OPENAI_BASE_URL``, and a named
    ``custom:<name>`` keeps the full name so the named arm honours the entry's api_mode/headers.
    """
    resolved_provider = main_provider
    explicit_base_url = runtime_base_url or None
    explicit_api_key = None
    if runtime_base_url and main_provider == "custom":
        # Anonymous custom endpoint — pass through explicit base_url + api_key.
        explicit_api_key = runtime_api_key or None
    elif main_provider.startswith("custom:"):
        # Named custom provider (custom_providers / providers dict entry).
        _has_named_entry = False
        with contextlib.suppress(ImportError):
            from hermes_cli.runtime_provider import _get_named_custom_provider
            _has_named_entry = _get_named_custom_provider(main_provider) is not None
        if _has_named_entry:
            # KEEP the full ``custom:<name>`` so the named arm honours the entry's api_mode
            # (collapsing to "custom" strips /anthropic → 404s). base_url/api_key come from the entry.
            explicit_base_url = None
        elif runtime_base_url:
            # Config-less named custom provider (live runtime only): anonymous custom arm + runtime key.
            # See #34777.
            resolved_provider = "custom"
            explicit_api_key = runtime_api_key or None
        elif runtime_api_key:
            explicit_api_key = runtime_api_key
    elif runtime_api_key:
        # Pin aux to the main session's working key, not a re-selected (maybe exhausted) pool key.
        explicit_api_key = runtime_api_key
    return resolved_provider, explicit_base_url, explicit_api_key


def _try_main_agent_model_fallback(
    failed_provider: str, task: str | None = None, reason: str = "error",
    failed_model: Optional[str] = None, failed_base_url: str = "", failure_scope: Any = None,
    failed_credential: str = "",
) -> tuple[Optional[Any], Optional[str], str]:
    """Last-resort fallback to the main agent provider + model after the configured chain is exhausted.
    ``failed_model`` scoping per ``_failed_backend_skip``; same-URL custom endpoints serve many models,
    so a hung aux model says nothing about the main model's health. Returns (client, model, label) or (None, None, "")."""
    ac = _auxiliary_client()
    runtime = ac._normalize_main_runtime(None)
    runtime_base_url = str(runtime.get("base_url") or "").strip()
    runtime_api_key = runtime.get("api_key", "")
    runtime_api_mode = str(runtime.get("api_mode") or "").strip()
    _runtime_provider = str(runtime.get("provider") or "").strip()
    _requested_provider = str(runtime.get("requested_provider") or "").strip()
    main_provider = (_runtime_provider or ac._read_main_provider() or "").strip()
    main_model = (str(runtime.get("model") or "").strip() or ac._read_main_model() or "").strip()
    # A live gateway runtime resolves a named custom route to bare ``custom`` + the session's
    # base_url/key and keeps the name only in ``requested_provider``. Prefer the named provider so
    # the fallback routes through its configured entry instead of the ambient custom endpoint
    # (OPENAI_BASE_URL), which is a different, unrelated server.
    if main_provider.lower() == "custom" and _requested_provider.lower().startswith("custom:"):
        with contextlib.suppress(ImportError):
            from hermes_cli.runtime_provider import _get_named_custom_provider
            if _get_named_custom_provider(_requested_provider.lower()) is not None:
                main_provider = _requested_provider.lower()
    if main_provider.lower() == "moa":
        # MoA virtual provider: fall back to the preset's aggregator (the acting model).
        _agg_provider, _agg_model = ac._resolve_moa_aggregator(main_model)
        if not _agg_provider or not _agg_model:
            return None, None, ""
        main_provider, main_model = _agg_provider, _agg_model
        # The facade's "moa://local" base_url / placeholder key belong to the virtual runtime.
        runtime = {}
        runtime_base_url = runtime_api_key = runtime_api_mode = ""
    if not main_provider or not main_model or main_provider.lower() in {"auto", ""}:
        return None, None, ""
    if task == "vision" and (
            main_provider in ac._PROVIDERS_WITHOUT_VISION or not ac._main_model_supports_vision(main_provider, main_model)):
        # Same capability gate as the auto-route (_vision_main_provider_client): handing an image to a
        # text-only main model turns a transient 429 into a guaranteed 400 (#108349).
        ac.logger.info("Auxiliary vision: %s on %s — main agent provider %s accepts no image input, not falling back",
                       reason, failed_provider, main_provider)
        return None, None, ""
    main_base_url = ac._custom_health_base_url(main_provider, runtime_base_url or None)
    account = ac.entry_credential({"provider": main_provider}, failed_provider)
    if ac._failed_backend_skip(
            failed_provider, failed_model, failed_base_url=failed_base_url, failed_credential=failed_credential,
            failure_scope=failure_scope)(main_provider, main_model, main_base_url, account):
        return None, None, ""
    if ac._is_provider_unhealthy(main_provider, main_base_url, main_model, account):
        ac._log_skip_unhealthy(main_provider, task, base_url=main_base_url, model=main_model)
        return None, None, ""
    is_custom_route = main_provider == "custom" or main_provider.startswith("custom:")
    if is_custom_route:
        resolved_provider, explicit_base_url, explicit_api_key = _main_route_override_args(
            main_provider, runtime_base_url, runtime_api_key)
        if resolved_provider.startswith("custom:") and runtime_base_url:
            # The live session's endpoint + credential compose over the named entry's defaults (same URL
            # unless the session was launch-bound), keeping the fallback on the endpoint main just used.
            explicit_base_url = runtime_base_url
            explicit_api_key = explicit_api_key or runtime_api_key or None
        api_mode = runtime_api_mode or None
    else:
        # Other providers keep their own credential resolution; only custom routes carry a runtime endpoint.
        resolved_provider, explicit_base_url, explicit_api_key, api_mode = main_provider, None, None, None
    try:
        client, resolved_model = ac.resolve_provider_client(
            provider=resolved_provider, model=main_model,
            explicit_base_url=explicit_base_url, explicit_api_key=explicit_api_key,
            api_mode=api_mode,
            **({"main_runtime": runtime or None} if is_custom_route else {}),
        )
    except Exception:
        ac.logger.debug("Auxiliary %s: main agent model fallback resolution failed", task or "call", exc_info=True)
        client, resolved_model = None, None
    if client is None:
        return None, None, ""
    label = f"main-agent({main_provider})"
    ac.logger.info("Auxiliary %s: %s on %s — falling back to main agent model %s (%s)",
                   task or "call", reason, failed_provider, label, resolved_model or main_model)
    return client, resolved_model or main_model, label
