"""The Vercel backend against the real, locked ``vercel`` SDK.

``test_vercel_sandbox_environment.py`` replaces ``vercel.sandbox`` with a fake module, so it cannot
see a name the installed SDK no longer exports or a resource request the SDK refuses. These tests
import the real package and stop only at the network call.
"""

import inspect

import pytest

sandbox_sdk = pytest.importorskip("vercel.sandbox")

from terminal_backends import vercel_sandbox


class _CreateCalled(Exception):
    pass


@pytest.fixture()
def create_calls(monkeypatch):
    calls: list[dict] = []

    real_create = sandbox_sdk.Sandbox.create  # an SDK without Sandbox.create fails here

    def create(**kwargs):
        inspect.signature(real_create).bind(**kwargs)  # TypeError on a keyword the SDK doesn't take
        calls.append(kwargs)
        raise _CreateCalled

    monkeypatch.setattr(sandbox_sdk.Sandbox, "create", staticmethod(create))
    monkeypatch.setattr(vercel_sandbox, "_load_snapshots", dict)
    return calls


@pytest.mark.parametrize(("cpu", "memory", "vcpus", "expected_memory"),
                         [(1, 5120, 1, None), (2, 2048, 2, None), (4, 0, 4, None), (3, 5120, 2, None),
                          (0.5, 5120, 1, None), (32, 0, 32, None), (40, 0, 32, None), (64, 0, 32, None),
                          (0, 5120, None, 5120), (0, 0, None, None)])
def test_container_resources_reach_sandbox_create(create_calls, cpu, memory, vcpus, expected_memory):
    with pytest.raises(_CreateCalled):
        vercel_sandbox.VercelSandboxEnvironment(cpu=cpu, memory=memory, persistent_filesystem=False)

    resources = create_calls[0]["resources"]
    if vcpus is None and expected_memory is None:
        assert resources is None
    else:
        assert isinstance(resources, sandbox_sdk.Resources)
        assert resources.vcpus == vcpus
        assert resources.memory == expected_memory


def test_default_45m_ttl_and_extend_timeout_bind_to_real_sdk(create_calls, monkeypatch):
    from datetime import timedelta

    monkeypatch.delenv("VERCEL_SANDBOX_TIMEOUT", raising=False)
    with pytest.raises(_CreateCalled):
        vercel_sandbox.VercelSandboxEnvironment(timeout=180, persistent_filesystem=False)

    assert create_calls[0]["timeout"] == timedelta(seconds=2700)
    # Verify our extend_timeout call shape binds cleanly against the real SDK signature.
    bound = inspect.signature(sandbox_sdk.Sandbox.extend_timeout).bind(
        object(), timedelta(seconds=vercel_sandbox._EXTEND_DURATION_SECONDS)
    )
    assert bound.arguments["duration"] == timedelta(seconds=1800)
