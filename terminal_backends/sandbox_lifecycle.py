"""Sandbox lifecycle provider contract: one interface for every ephemeral-sandbox backend.

The terminal-environment registry (``terminal_backends.backends``) builds the environment a
command runs in; this module is the *lifecycle* plane on top of it — the inventory and
reclamation calls a host reaper/watch uses: list instances, destroy one, list snapshots,
delete a snapshot. A provider is chosen by config alone, so a local ephemeral-container host
can replace a cloud one without touching callers::

    terminal:
      sandbox_lifecycle:
        provider: vercel            # name in the provider registry (register_provider)
        # Per-backend settings live under the provider's own key; only the selected
        # provider's block is read and passed to its factory.
        vercel:
          api_base: https://api.vercel.com
          timeout_seconds: 60
          retries: 3                # total attempts (1 = one try, no retry)
        # Shape for a local ephemeral-container host (e.g. Docker on a Mac Studio); accepted
        # by the schema here, with no implementation in this tree yet:
        docker:
          host: unix:///var/run/docker.sock
          label_prefix: hermes-sandbox
          prune_stopped_after_seconds: 7200

``get_provider()`` with no name reads ``terminal.sandbox_lifecycle.provider`` and builds the
provider with the settings block under that name. ``register_provider(name, factory)`` adds a
backend; ``factory(settings: Mapping) -> SandboxLifecycleProvider``.

This module imports stdlib + httpx only (no Hermes or Vercel SDK import at module level), so a
host-side reaper can import it outside the Hermes venv; the Vercel adapter resolves credentials
through Hermes' profile secret scope lazily when that is importable (see
``_profile_credentials``).
"""

import abc
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx

__all__ = [
    "SandboxInstance",
    "SandboxLifecycleError",
    "SandboxLifecycleProvider",
    "SandboxSnapshot",
    "UnknownLifecycleProviderError",
    "VercelCredentialsMissing",
    "VercelSandboxLifecycle",
    "get_provider",
    "register_provider",
    "registered_providers",
]

# Config key that selects the provider and holds each provider's settings block.
CONFIG_SECTION = "terminal.sandbox_lifecycle"
# Config keys the provider switcher reads; named in every selection error.
PROVIDER_CONFIG_KEY = f"{CONFIG_SECTION}.provider"

_DEFAULT_VERCEL_API_BASE = "https://api.vercel.com"
_TOKEN_VARS = ("VERCEL_TOKEN", "VERCEL_PROJECT_ID", "VERCEL_TEAM_ID")
_DEFAULT_TIMEOUT_SECONDS = 60.0
_DEFAULT_RETRIES = 3
_RETRY_BACKOFF_STEP_SECONDS = 0.1
_TRANSIENT_STATUS_CODES = frozenset({408, 425, 429, 500, 502, 503, 504})
_PAGE_LIMIT = 50
_MAX_PAGES = 50


class SandboxLifecycleError(RuntimeError):
    """A lifecycle provider could not be selected, or a backend lifecycle call failed."""


class UnknownLifecycleProviderError(SandboxLifecycleError, ValueError):
    """No provider (or an unregistered one) is named by ``terminal.sandbox_lifecycle.provider``."""


class VercelCredentialsMissing(SandboxLifecycleError):
    """The serving profile's secret scope lacks part of the Vercel token triple."""

    def __init__(self, missing: tuple[str, ...]):
        self.missing = missing
        super().__init__(
            "VERCEL_TOKEN, VERCEL_PROJECT_ID and VERCEL_TEAM_ID are not all set for this profile "
            f"(missing {', '.join(missing)}): add them to this profile's .env (or its secret source). "
            "Another profile's Vercel credentials are never used for it."
        )


@dataclass
class SandboxInstance:
    """One sandbox object an ephemeral-sandbox backend still holds in its inventory."""

    name: str
    status: str
    created_at_ms: int
    tags: dict[str, str] = field(default_factory=dict)
    persistent: bool = False
    vcpus: int | None = None
    # Optional backend details a host reaper/watch reads where the backend exposes them; None when
    # it has no such knob (Vercel's ``timeout``, ``statusUpdatedAt`` and ``currentSessionId``).
    timeout_ms: int | None = None
    status_updated_at_ms: int | None = None
    current_session_id: str | None = None


@dataclass
class SandboxSnapshot:
    """One snapshot object an ephemeral-sandbox backend lists, live or deleted."""

    id: str
    status: str
    created_at_ms: int
    size_bytes: int = 0
    # Optional backend details (Vercel's ``expiresAt`` and ``sourceSessionId``).
    expires_at_ms: int | None = None
    source_session_id: str | None = None


class SandboxLifecycleProvider(abc.ABC):
    """One ephemeral-sandbox backend's lifecycle calls: inventory and reclamation.

    Callers (a host reaper, a read-only watch) speak only this interface, so swapping the
    backend is config-only: ``terminal.sandbox_lifecycle.provider`` names the provider and
    ``terminal.sandbox_lifecycle.<provider>`` holds its settings.
    """

    name: str = ""

    @abc.abstractmethod
    def list_instances(self) -> list[SandboxInstance]:
        """Every sandbox object the backend still holds, in any status."""

    @abc.abstractmethod
    def destroy(self, name: str) -> bool:
        """Delete sandbox *name*. True when it is gone (deleted now, or already absent — 404)."""

    @abc.abstractmethod
    def list_snapshots(self) -> list[SandboxSnapshot]:
        """Every snapshot object the backend lists, live or deleted."""

    @abc.abstractmethod
    def delete_snapshot(self, snapshot_id: str) -> bool:
        """Delete snapshot *snapshot_id*. True when it is gone (deleted now, or already absent)."""


ProviderFactory = Callable[[Mapping[str, Any]], SandboxLifecycleProvider]

_PROVIDERS: dict[str, ProviderFactory] = {}


def register_provider(name: str, factory: ProviderFactory) -> None:
    """Register *factory* under *name* (``factory(settings) -> SandboxLifecycleProvider``)."""
    slug = (name or "").strip().lower()
    if not slug:
        raise ValueError("a sandbox lifecycle provider needs a non-empty name")
    if not callable(factory):
        raise TypeError(
            f"sandbox lifecycle provider {slug!r}: factory must be callable"
        )
    _PROVIDERS[slug] = factory


def registered_providers() -> tuple[str, ...]:
    """Names available to ``terminal.sandbox_lifecycle.provider``, sorted."""
    return tuple(sorted(_PROVIDERS))


def _lifecycle_config() -> dict[str, Any]:
    """The ``terminal.sandbox_lifecycle`` section of the active Hermes config."""
    try:
        from hermes_cli import config  # health: allow PLC0415 -- optional Hermes dep
    except ImportError as exc:
        raise UnknownLifecycleProviderError(
            f"cannot read `{CONFIG_SECTION}`: Hermes' config loader is not importable here ({exc})"
        ) from exc
    loaded = config.load_config_readonly() or {}
    terminal = loaded.get("terminal") or {}
    if not isinstance(terminal, Mapping):
        return {}
    section = terminal.get("sandbox_lifecycle")
    return dict(section) if isinstance(section, Mapping) else {}


def get_provider(
    name: str | None = None, *, config: Mapping[str, Any] | None = None
) -> SandboxLifecycleProvider:
    """Build the configured lifecycle provider.

    ``name`` overrides the provider name; otherwise ``terminal.sandbox_lifecycle.provider``
    decides. ``config`` is the ``terminal.sandbox_lifecycle`` section itself (for callers that
    already hold it); when omitted it is read from the active Hermes config. The selected
    provider's settings block (``terminal.sandbox_lifecycle.<provider>``) is handed to its
    factory and nothing from another provider's block is.
    """
    section = dict(config) if config is not None else _lifecycle_config()
    raw_name = name if name is not None else section.get("provider")
    provider_name = raw_name.strip().lower() if isinstance(raw_name, str) else ""
    if not provider_name:
        known = ", ".join(registered_providers()) or "(none registered)"
        raise UnknownLifecycleProviderError(
            f"`{PROVIDER_CONFIG_KEY}` is not configured; set it to one of: {known}"
        )
    factory = _PROVIDERS.get(provider_name)
    if factory is None:
        known = ", ".join(registered_providers()) or "(none registered)"
        raise UnknownLifecycleProviderError(
            f"unknown sandbox lifecycle provider {provider_name!r} in `{PROVIDER_CONFIG_KEY}`; "
            f"registered providers: {known}"
        )
    settings_key = f"{CONFIG_SECTION}.{provider_name}"
    raw_settings = section.get(provider_name)
    if raw_settings is None:
        settings: dict[str, Any] = {}
    elif isinstance(raw_settings, Mapping):
        settings = dict(raw_settings)
    else:
        raise UnknownLifecycleProviderError(
            f"`{settings_key}` must be a mapping of settings, got {type(raw_settings).__name__}"
        )
    return factory(settings)


def _profile_credentials() -> tuple[str, str, str]:
    """(token, project_id, team_id) for the serving profile, resolved like the Vercel backend.

    Hermes' ``agent.secret_scope.get_secret`` reads the bound profile's secret scope — a
    multiplexed gateway never writes one profile's ``.env`` into ``os.environ`` — and on a
    single-profile process it is an overlay over ``os.environ``. The process env is read
    directly ONLY when ``agent.secret_scope`` is not importable (a host-side script running
    outside Hermes with the triple injected by the credential broker).
    """
    try:
        from agent import secret_scope  # health: allow PLC0415 -- optional Hermes dep
    except ImportError:
        secret_scope = None
    if secret_scope is not None:
        try:
            values = {
                name: (secret_scope.get_secret(name) or "").strip()
                for name in _TOKEN_VARS
            }
        except Exception as exc:
            raise SandboxLifecycleError(
                f"cannot read this profile's Vercel sandbox credentials from its secret scope: {exc}"
            ) from exc
    else:
        values = {name: (os.environ.get(name) or "").strip() for name in _TOKEN_VARS}
    missing = tuple(name for name, value in values.items() if not value)
    if missing:
        raise VercelCredentialsMissing(missing)
    return values["VERCEL_TOKEN"], values["VERCEL_PROJECT_ID"], values["VERCEL_TEAM_ID"]


def _instance_from_api(raw: Mapping[str, Any]) -> SandboxInstance:
    tags = raw.get("tags")

    def _int(key: str) -> int | None:
        value = raw.get(key)
        return value if isinstance(value, int) else None

    session = raw.get("currentSessionId")
    return SandboxInstance(
        name=str(raw.get("name") or raw.get("id") or ""),
        status=str(raw.get("status") or ""),
        created_at_ms=int(raw.get("createdAt") or 0),
        tags={str(k): str(v) for k, v in tags.items()}
        if isinstance(tags, Mapping)
        else {},
        persistent=bool(raw.get("persistent")),
        vcpus=_int("vcpus"),
        timeout_ms=_int("timeout"),
        status_updated_at_ms=_int("statusUpdatedAt"),
        current_session_id=session if isinstance(session, str) and session else None,
    )


def _snapshot_from_api(raw: Mapping[str, Any]) -> SandboxSnapshot:
    source = raw.get("sourceSessionId")
    return SandboxSnapshot(
        id=str(raw.get("id") or ""),
        status=str(raw.get("status") or ""),
        created_at_ms=int(raw.get("createdAt") or 0),
        size_bytes=int(raw.get("sizeBytes") or 0),
        expires_at_ms=raw["expiresAt"]
        if isinstance(raw.get("expiresAt"), int)
        else None,
        source_session_id=source if isinstance(source, str) and source else None,
    )


class VercelSandboxLifecycle(SandboxLifecycleProvider):
    """Vercel Sandbox lifecycle over the v2 HTTP API, without importing the Vercel SDK.

    Calls the same four endpoints the Vercel backend's SDK calls use:
      ``GET    /v2/sandboxes`` (``project`` + ``teamId``, cursor-paginated)
      ``DELETE /v2/sandboxes/{name}`` (``projectId`` + ``teamId``)
      ``GET    /v2/sandboxes/snapshots`` (``project`` + ``teamId``, cursor-paginated)
      ``DELETE /v2/sandboxes/snapshots/{id}`` (``teamId``)

    A 404 on either delete means the object is already gone and counts as success. Transient
    failures (408/425/429/5xx, transport errors) retry with backoff. The ``retries`` setting
    is the TOTAL number of attempts (not extra retries after a first try), so ``retries: 1``
    means a single attempt with no retry at all.
    """

    name = "vercel"

    def __init__(
        self,
        settings: Mapping[str, Any] | None = None,
        *,
        api_base: str | None = None,
        transport: httpx.BaseTransport | None = None,
        credentials: tuple[str, str, str] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        cfg = dict(settings or {})
        raw_base = api_base or cfg.get("api_base") or _DEFAULT_VERCEL_API_BASE
        self.api_base = str(raw_base).rstrip("/")
        self.timeout_seconds = float(
            cfg.get("timeout_seconds") or _DEFAULT_TIMEOUT_SECONDS
        )
        self.retries = max(1, int(cfg.get("retries") or _DEFAULT_RETRIES))
        self._transport = transport
        self._credentials_override = credentials
        self._sleep = sleep

    def _credentials(self) -> tuple[str, str, str]:
        if self._credentials_override is not None:
            return self._credentials_override
        return _profile_credentials()

    def _call(
        self,
        method: str,
        path: str,
        *,
        label: str,
        project_param: str | None,
        extra_params: Mapping[str, str] | None = None,
        allow_404: bool = False,
    ) -> httpx.Response | None:
        """One v2 call with the transient-retry discipline. 404 -> None when *allow_404*."""
        token, project_id, team_id = self._credentials()
        params: dict[str, str] = {"teamId": team_id}
        if project_param:
            params[project_param] = project_id
        if extra_params:
            params.update(extra_params)
        headers = {"authorization": f"Bearer {token}"}
        url = f"{self.api_base}{path}"
        attempt = 0
        while True:
            attempt += 1
            try:
                with httpx.Client(
                    transport=self._transport, timeout=self.timeout_seconds
                ) as client:
                    response = client.request(
                        method, url, params=params, headers=headers
                    )
            except httpx.HTTPError as exc:
                if attempt >= self.retries:
                    raise SandboxLifecycleError(
                        f"Vercel {label} failed: {exc}"
                    ) from exc
                self._sleep(_RETRY_BACKOFF_STEP_SECONDS * attempt)
                continue
            if (
                response.status_code in _TRANSIENT_STATUS_CODES
                and attempt < self.retries
            ):
                self._sleep(_RETRY_BACKOFF_STEP_SECONDS * attempt)
                continue
            if response.status_code == 404:
                if allow_404:
                    return None
                raise SandboxLifecycleError(f"Vercel {label}: 404 for {path}")
            if response.status_code >= 400:
                raise SandboxLifecycleError(
                    f"Vercel {label} failed: HTTP {response.status_code} {response.text[:200]}"
                )
            return response

    def _paginate(self, path: str, key: str, *, label: str) -> list[Mapping[str, Any]]:
        items: list[Mapping[str, Any]] = []
        cursor: str | None = None
        for _ in range(_MAX_PAGES):
            extra: dict[str, str] = {"limit": str(_PAGE_LIMIT)}
            if cursor:
                extra["cursor"] = cursor
            response = self._call(
                "GET", path, label=label, project_param="project", extra_params=extra
            )
            if response is None:  # pragma: no cover - allow_404 is False for list calls
                raise SandboxLifecycleError(
                    f"Vercel {label}: unexpected 404 for {path}"
                )
            try:
                body = response.json()
            except ValueError as exc:
                raise SandboxLifecycleError(
                    f"Vercel {label}: malformed JSON response: {exc}"
                ) from exc
            if not isinstance(body, Mapping):
                raise SandboxLifecycleError(
                    f"Vercel {label}: unexpected response shape"
                )
            page = body.get(key) or []
            if isinstance(page, list):
                items.extend(item for item in page if isinstance(item, Mapping))
            pagination = body.get("pagination")
            cursor = pagination.get("next") if isinstance(pagination, Mapping) else None
            if not cursor:
                return items
        raise SandboxLifecycleError(
            f"Vercel {label}: pagination did not terminate after {_MAX_PAGES} pages"
        )

    def list_instances(self) -> list[SandboxInstance]:
        return [
            _instance_from_api(raw)
            for raw in self._paginate(
                "/v2/sandboxes", "sandboxes", label="list sandboxes"
            )
        ]

    def destroy(self, name: str) -> bool:
        if not name:
            raise ValueError("destroy() needs a sandbox name")
        self._call(
            "DELETE",
            f"/v2/sandboxes/{quote(name, safe='')}",
            label="destroy sandbox",
            project_param="projectId",
            allow_404=True,
        )
        return True

    def list_snapshots(self) -> list[SandboxSnapshot]:
        return [
            _snapshot_from_api(raw)
            for raw in self._paginate(
                "/v2/sandboxes/snapshots", "snapshots", label="list snapshots"
            )
        ]

    def delete_snapshot(self, snapshot_id: str) -> bool:
        if not snapshot_id:
            raise ValueError("delete_snapshot() needs a snapshot id")
        self._call(
            "DELETE",
            f"/v2/sandboxes/snapshots/{quote(snapshot_id, safe='')}",
            label="delete snapshot",
            project_param=None,
            allow_404=True,
        )
        return True


register_provider("vercel", lambda settings: VercelSandboxLifecycle(settings))
