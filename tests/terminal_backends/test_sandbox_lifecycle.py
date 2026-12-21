"""Sandbox lifecycle provider contract + the Vercel adapter over a fake HTTP transport.

No network and no Vercel writes: every request goes through ``httpx.MockTransport``.
"""

import httpx
import pytest

from terminal_backends import sandbox_lifecycle
from terminal_backends.sandbox_lifecycle import (
    SandboxInstance,
    SandboxLifecycleError,
    SandboxLifecycleProvider,
    SandboxSnapshot,
    UnknownLifecycleProviderError,
    VercelCredentialsMissing,
    VercelSandboxLifecycle,
    get_provider,
    register_provider,
)

_CREDS = ("vtok-1", "prj_1", "team_1")


class _Wire:
    """Records every request and answers from a handler ``(request) -> (status, payload)``."""

    def __init__(self, handler):
        self.requests: list[httpx.Request] = []
        self._handler = handler
        self.sleeps: list[float] = []

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._answer)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status, payload = self._handler(request)
        return httpx.Response(status, json=payload, request=request)

    def provider(self, **kwargs) -> VercelSandboxLifecycle:
        kwargs.setdefault("credentials", _CREDS)
        return VercelSandboxLifecycle(
            transport=self.transport(), sleep=self.sleeps.append, **kwargs
        )


def _params(request: httpx.Request) -> dict[str, str]:
    return dict(request.url.params)


_BOX_ALPHA = {
    "name": "sbx_alpha",
    "status": "running",
    "createdAt": 1797797541492,
    "statusUpdatedAt": 1797797550000,
    "persistent": False,
    "vcpus": 2,
    "timeout": 2700000,
    "tags": {
        "hermes": "sandbox",
        "hermes_profile": "ms-worker",
        "hermes_task": "t_abc",
    },
    "currentSessionId": "sbx_alpha",
}
_BOX_BETA = {
    "name": "sbx_beta",
    "status": "stopped",
    "createdAt": 1797000000000,
    "persistent": True,
    "vcpus": 1,
    "timeout": 300000,
}


class TestVercelListInstances:
    def test_list_maps_api_fields_onto_sandbox_instances(self):
        def handler(request):
            return 200, {
                "sandboxes": [_BOX_ALPHA],
                "pagination": {"count": 1, "next": None},
            }

        wire = _Wire(handler)
        instances = wire.provider().list_instances()

        assert instances == [
            SandboxInstance(
                name="sbx_alpha",
                status="running",
                created_at_ms=1797797541492,
                tags={
                    "hermes": "sandbox",
                    "hermes_profile": "ms-worker",
                    "hermes_task": "t_abc",
                },
                persistent=False,
                vcpus=2,
                timeout_ms=2700000,
                status_updated_at_ms=1797797550000,
                current_session_id="sbx_alpha",
            )
        ]
        assert len(wire.requests) == 1
        request = wire.requests[0]
        assert request.method == "GET"
        assert request.url.path == "/v2/sandboxes"
        assert _params(request)["project"] == "prj_1"
        assert _params(request)["teamId"] == "team_1"
        assert request.headers["authorization"] == "Bearer vtok-1"

    def test_list_follows_the_pagination_cursor_to_the_end(self):
        def handler(request):
            cursor = _params(request).get("cursor")
            if cursor is None:
                return 200, {
                    "sandboxes": [_BOX_ALPHA],
                    "pagination": {"count": 2, "next": "cur-2"},
                }
            assert cursor == "cur-2"
            return 200, {
                "sandboxes": [_BOX_BETA],
                "pagination": {"count": 2, "next": None},
            }

        wire = _Wire(handler)
        instances = wire.provider().list_instances()

        assert [i.name for i in instances] == ["sbx_alpha", "sbx_beta"]
        assert instances[1].tags == {}
        assert instances[1].persistent is True
        assert instances[1].vcpus == 1
        assert instances[1].timeout_ms == 300000
        assert instances[1].status_updated_at_ms is None
        assert instances[1].current_session_id is None
        assert len(wire.requests) == 2
        assert "cursor" not in _params(wire.requests[0])
        assert _params(wire.requests[1])["cursor"] == "cur-2"

    def test_list_failure_raises_a_lifecycle_error(self):
        wire = _Wire(lambda request: (400, {"error": {"message": "Invalid request"}}))

        with pytest.raises(SandboxLifecycleError, match="list sandboxes"):
            wire.provider().list_instances()


class TestVercelDestroy:
    def test_destroy_calls_the_sandbox_delete_endpoint(self):
        wire = _Wire(lambda request: (200, {"sandbox": {"name": "sbx_alpha"}}))

        assert wire.provider().destroy("sbx_alpha") is True

        request = wire.requests[0]
        assert request.method == "DELETE"
        assert request.url.path == "/v2/sandboxes/sbx_alpha"
        assert _params(request)["projectId"] == "prj_1"
        assert _params(request)["teamId"] == "team_1"
        assert request.headers["authorization"] == "Bearer vtok-1"

    def test_destroy_404_is_gone_not_a_failure(self):
        """A box already reclaimed by another pass is gone, not an error."""
        wire = _Wire(lambda request: (404, {"error": {"code": "not_found"}}))

        assert wire.provider().destroy("sbx_missing") is True

        assert len(wire.requests) == 1

    def test_destroy_retries_a_transient_failure(self):
        answers = iter([(503, {"error": {"code": "server_error"}}), (200, {})])
        wire = _Wire(lambda request: next(answers))

        assert wire.provider().destroy("sbx_alpha") is True

        assert len(wire.requests) == 2
        assert wire.sleeps == [0.1]

    def test_destroy_gives_up_after_the_configured_retries(self):
        wire = _Wire(lambda request: (500, {"error": {"code": "server_error"}}))

        with pytest.raises(SandboxLifecycleError, match="destroy sandbox"):
            wire.provider(settings={"retries": 2}).destroy("sbx_alpha")

        assert len(wire.requests) == 2

    def test_destroy_refuses_an_empty_name_before_any_request(self):
        wire = _Wire(lambda request: (200, {}))

        with pytest.raises(ValueError, match="sandbox name"):
            wire.provider().destroy("")

        assert wire.requests == []


class TestVercelSnapshots:
    def test_list_snapshots_maps_api_fields(self):
        snap = {
            "id": "snap_1",
            "status": "created",
            "createdAt": 1797000000000,
            "sizeBytes": 800000000,
            "expiresAt": 1797600000000,
            "sourceSessionId": "sbx_alpha",
        }

        def handler(request):
            return 200, {"snapshots": [snap], "pagination": {"count": 1, "next": None}}

        wire = _Wire(handler)
        snapshots = wire.provider().list_snapshots()

        assert snapshots == [
            SandboxSnapshot(
                id="snap_1",
                status="created",
                created_at_ms=1797000000000,
                size_bytes=800000000,
                expires_at_ms=1797600000000,
                source_session_id="sbx_alpha",
            )
        ]
        request = wire.requests[0]
        assert request.method == "GET"
        assert request.url.path == "/v2/sandboxes/snapshots"
        assert _params(request)["project"] == "prj_1"
        assert _params(request)["teamId"] == "team_1"

    def test_delete_snapshot_calls_the_snapshot_delete_endpoint(self):
        wire = _Wire(
            lambda request: (200, {"snapshot": {"id": "snap_1", "status": "deleted"}})
        )

        assert wire.provider().delete_snapshot("snap_1") is True

        request = wire.requests[0]
        assert request.method == "DELETE"
        assert request.url.path == "/v2/sandboxes/snapshots/snap_1"
        assert _params(request)["teamId"] == "team_1"
        assert "project" not in _params(request) and "projectId" not in _params(request)

    def test_delete_snapshot_404_is_gone_not_a_failure(self):
        wire = _Wire(lambda request: (404, {"error": {"code": "not_found"}}))

        assert wire.provider().delete_snapshot("snap_missing") is True

        assert len(wire.requests) == 1

    def test_delete_snapshot_failure_raises_a_lifecycle_error(self):
        wire = _Wire(lambda request: (403, {"error": {"code": "forbidden"}}))

        with pytest.raises(SandboxLifecycleError, match="delete snapshot"):
            wire.provider().delete_snapshot("snap_1")


class _FakeSettingsProvider(SandboxLifecycleProvider):
    name = "fake"

    def __init__(self, settings):
        self.settings = settings

    def list_instances(self):
        return []

    def destroy(self, name):
        return True

    def list_snapshots(self):
        return []

    def delete_snapshot(self, snapshot_id):
        return True


@pytest.fixture
def fake_provider_factory():
    """Register a throwaway provider under ``fake`` and capture the settings it receives."""
    seen: list[dict] = []

    def factory(settings):
        seen.append(dict(settings))
        return _FakeSettingsProvider(settings)

    register_provider("fake", factory)
    try:
        yield seen
    finally:
        sandbox_lifecycle._PROVIDERS.pop("fake", None)


class TestProviderSelection:
    def test_provider_name_comes_from_config_with_its_own_settings_block(
        self, fake_provider_factory
    ):
        provider = get_provider(
            config={
                "provider": "fake",
                "fake": {
                    "host": "unix:///var/run/docker.sock",
                    "label_prefix": "hermes-sandbox",
                },
                "vercel": {"api_base": "https://ignored.example"},
            }
        )

        assert isinstance(provider, _FakeSettingsProvider)
        assert provider.settings == {
            "host": "unix:///var/run/docker.sock",
            "label_prefix": "hermes-sandbox",
        }
        assert fake_provider_factory == [provider.settings]

    def test_vercel_is_registered_and_built_from_its_settings_block(self):
        provider = get_provider(
            config={
                "provider": "vercel",
                "vercel": {
                    "api_base": "https://alt.example/",
                    "timeout_seconds": 5,
                    "retries": 2,
                },
            }
        )

        assert isinstance(provider, VercelSandboxLifecycle)
        assert isinstance(provider, SandboxLifecycleProvider)
        assert provider.name == "vercel"
        assert provider.api_base == "https://alt.example"
        assert provider.timeout_seconds == 5.0
        assert provider.retries == 2

    def test_vercel_defaults_apply_without_a_settings_block(self):
        provider = get_provider(config={"provider": "vercel"})

        assert isinstance(provider, VercelSandboxLifecycle)
        assert provider.api_base == "https://api.vercel.com"
        assert provider.timeout_seconds == 60.0
        assert provider.retries == 3

    def test_explicit_name_overrides_the_configured_provider(self):
        provider = get_provider(
            "vercel", config={"vercel": {"api_base": "https://named.example"}}
        )

        assert isinstance(provider, VercelSandboxLifecycle)
        assert provider.api_base == "https://named.example"

    def test_configured_provider_is_read_from_hermes_config(self, monkeypatch):
        import hermes_cli.config as hermes_config

        monkeypatch.setattr(
            hermes_config,
            "load_config_readonly",
            lambda: {
                "terminal": {
                    "sandbox_lifecycle": {
                        "provider": "vercel",
                        "vercel": {"api_base": "https://cfg.example", "retries": 1},
                    }
                }
            },
        )

        provider = get_provider()

        assert isinstance(provider, VercelSandboxLifecycle)
        assert provider.api_base == "https://cfg.example"
        assert provider.retries == 1

    def test_unknown_provider_error_names_the_config_key(self):
        with pytest.raises(UnknownLifecycleProviderError) as excinfo:
            get_provider(config={"provider": "docker"})

        message = str(excinfo.value)
        assert "terminal.sandbox_lifecycle.provider" in message
        assert "docker" in message
        assert "vercel" in message

    def test_unconfigured_provider_error_names_the_config_key(self):
        with pytest.raises(
            UnknownLifecycleProviderError, match="terminal.sandbox_lifecycle.provider"
        ):
            get_provider(config={})

    def test_a_non_mapping_settings_block_is_refused(self):
        with pytest.raises(
            UnknownLifecycleProviderError, match="terminal.sandbox_lifecycle.vercel"
        ):
            get_provider(config={"provider": "vercel", "vercel": "not-a-mapping"})


class TestVercelCredentials:
    def test_credentials_come_from_the_profiles_secret_scope_not_the_process_env(
        self, monkeypatch
    ):
        """A routed profile's own triple wins; another profile's env value is never used."""
        from agent import secret_scope

        for name, value in zip(
            ("VERCEL_TOKEN", "VERCEL_PROJECT_ID", "VERCEL_TEAM_ID"),
            ("env-token", "env-project", "env-team"),
        ):
            monkeypatch.setenv(name, value)
        profile_values = {
            "VERCEL_TOKEN": "profile-token",
            "VERCEL_PROJECT_ID": "prj_profile",
            "VERCEL_TEAM_ID": "team_profile",
        }
        monkeypatch.setattr(
            secret_scope,
            "get_secret",
            lambda name, default=None: profile_values.get(name),
        )
        wire = _Wire(
            lambda request: (200, {"sandboxes": [], "pagination": {"next": None}})
        )

        provider = VercelSandboxLifecycle(
            transport=wire.transport(), sleep=wire.sleeps.append
        )
        assert provider.list_instances() == []

        request = wire.requests[0]
        assert request.headers["authorization"] == "Bearer profile-token"
        assert _params(request)["project"] == "prj_profile"
        assert _params(request)["teamId"] == "team_profile"

    def test_missing_profile_credentials_are_refused_before_any_request(
        self, monkeypatch
    ):
        from agent import secret_scope

        for name in ("VERCEL_TOKEN", "VERCEL_PROJECT_ID", "VERCEL_TEAM_ID"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setattr(
            secret_scope, "get_secret", lambda name, default=None: default
        )
        wire = _Wire(
            lambda request: (200, {"sandboxes": [], "pagination": {"next": None}})
        )

        provider = VercelSandboxLifecycle(
            transport=wire.transport(), sleep=wire.sleeps.append
        )
        with pytest.raises(VercelCredentialsMissing, match="VERCEL_PROJECT_ID"):
            provider.list_instances()

        assert wire.requests == []
