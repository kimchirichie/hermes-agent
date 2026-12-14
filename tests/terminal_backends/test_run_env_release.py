"""release_run_env retires the cloud-sandbox env a finished run created.

The per-turn ``cleanup_vm(task_id)`` addresses the env by the TURN's id, but a Vercel sandbox is
cached under its SESSION key (``session:<key>``) or ``"default"``, so it could never find it: a
one-shot run (``chat -q``, ``-z``, a kanban card) exited leaving its box running, and the nightly
sweeper destroyed it a day later. These tests pin the guards that make the release safe.
"""

from __future__ import annotations

import threading
import types

import pytest

from terminal_backends import lifecycle


class _CloudEnv:
    """A stand-in for a non-persistent cloud sandbox env."""

    def __init__(self, *, persistent=False, release=True):
        self._persistent = persistent
        self._release_when_run_finishes = release
        self.env_type = "vercel_sandbox"
        self.cleaned = 0

    def cleanup(self, **_):
        self.cleaned += 1


@pytest.fixture()
def caches(monkeypatch):
    """Patch the terminal tool's env caches with fresh ones and yield (envs, in_flight)."""
    envs: dict = {}
    in_flight: dict = {}
    monkeypatch.setattr("tools.terminal_tool._active_environments", envs)
    monkeypatch.setattr("tools.terminal_tool._calls_in_flight", in_flight)
    monkeypatch.setattr("tools.terminal_tool._env_lock", threading.Lock())
    monkeypatch.setattr("tools.terminal_tool._resolve_container_task_id", lambda tid: f"session:{tid}")
    return envs, in_flight


@pytest.fixture()
def finite(monkeypatch):
    """Make the turn read as one-shot without a bound admission."""
    monkeypatch.setattr("gateway.session_finite.is_finite_turn", lambda: True)


def test_releases_a_finished_one_shot_runs_sandbox(caches, finite):
    envs, _ = caches
    env = _CloudEnv()
    envs["session:turn-1"] = env

    assert lifecycle.release_run_env("turn-1") is True
    assert env.cleaned == 1
    assert "session:turn-1" not in envs


def test_keeps_a_persistent_sandbox(caches, finite):
    """A persistent filesystem IS the task's state: stopping it would discard the work."""
    envs, _ = caches
    env = _CloudEnv(persistent=True)
    envs["session:turn-1"] = env

    assert lifecycle.release_run_env("turn-1") is False
    assert env.cleaned == 0


def test_keeps_a_live_conversations_sandbox(caches, monkeypatch):
    """Only a one-off turn releases; a live conversation keeps its box for its next turn."""
    envs, _ = caches
    monkeypatch.setattr("gateway.session_finite.is_finite_turn", lambda: False)
    env = _CloudEnv()
    envs["session:turn-1"] = env

    assert lifecycle.release_run_env("turn-1") is False
    assert env.cleaned == 0


def test_session_ending_releases_without_the_one_shot_probe(caches):
    envs, _ = caches
    env = _CloudEnv()
    envs["session:turn-1"] = env

    assert lifecycle.release_run_env("turn-1", session_ending=True) is True
    assert env.cleaned == 1


def test_skips_when_a_terminal_call_is_in_flight(caches, finite):
    envs, in_flight = caches
    env = _CloudEnv()
    envs["session:turn-1"] = env
    in_flight["session:turn-1"] = 1

    assert lifecycle.release_run_env("turn-1") is False
    assert env.cleaned == 0


def test_skips_a_backend_that_does_not_release_on_run_end(caches, finite):
    """Only a cloud sandbox whose filesystem is not task state declares the release flag."""
    envs, _ = caches
    env = _CloudEnv(release=False)
    envs["session:turn-1"] = env

    assert lifecycle.release_run_env("turn-1") is False
    assert env.cleaned == 0


def test_keeps_the_sandbox_while_a_background_process_runs_in_it(caches, finite, monkeypatch):
    envs, _ = caches
    env = _CloudEnv()
    envs["session:turn-1"] = env

    class _Registry:
        def has_running_in_env(self, key, environment):
            return True

    fake = types.SimpleNamespace(process_registry=_Registry())
    monkeypatch.setitem(__import__("sys").modules, "terminal_backends.process_registry", fake)

    assert lifecycle.release_run_env("turn-1") is False
    assert env.cleaned == 0


def test_no_cached_env_is_a_no_op(caches, finite):
    assert lifecycle.release_run_env("turn-missing") is False


def test_retire_run_sandboxes_destroys_every_cloud_env(caches):
    """The hard-exit path (os._exit after SIGTERM) cannot unwind, so it retires the boxes directly."""
    envs, _ = caches
    cloud, persistent, local = _CloudEnv(), _CloudEnv(persistent=True), _CloudEnv(release=False)
    envs.update({"session:a": cloud, "session:b": persistent, "session:c": local})

    assert lifecycle.retire_run_sandboxes() == 1
    assert cloud.cleaned == 1
    assert persistent.cleaned == 0 and local.cleaned == 0
