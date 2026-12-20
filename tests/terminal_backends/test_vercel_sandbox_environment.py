"""Unit tests for the Vercel Sandbox terminal backend."""

from __future__ import annotations

import hashlib
import importlib
import io
import re
import sys
import tarfile
import threading
import types
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from pathlib import Path
from types import SimpleNamespace

import pytest


class _FakeRunResult:
    def __init__(self, output: str | bytes = "", exit_code: int = 0):
        self._output = output
        self.exit_code = exit_code

    def output(self) -> str | bytes:
        return self._output


class _FakeSandboxStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"
    ABORTED = "aborted"
    SNAPSHOTTING = "snapshotting"


@dataclass(frozen=True)
class _FakeSnapshot:
    snapshot_id: str


class _FakeSandbox:
    def __init__(
        self,
        *,
        cwd: str = "/vercel/sandbox",
        home: str = "/home/vercel",
        status: _FakeSandboxStatus = _FakeSandboxStatus.RUNNING,
    ):
        self.sandbox = SimpleNamespace(cwd=cwd, id="sb-123")
        self.status = status
        self.home = home
        self.closed = 0
        self.client = SimpleNamespace(close=self._close)
        self.run_command_calls: list[tuple[str, list[str], dict]] = []
        self.run_command_side_effects: list[object] = []
        self.write_files_calls: list[list[dict[str, object]]] = []
        self.write_files_side_effects: list[object] = []
        self.download_file_calls: list[tuple[str, Path]] = []
        self.download_file_side_effects: list[object] = []
        self.download_file_content = b""
        self.stop_calls: list[tuple[tuple, dict]] = []
        self.snapshot_calls: list[tuple[tuple, dict]] = []
        self.snapshot_side_effects: list[object] = []
        self.snapshot_id = "snap_default"
        self.refresh_calls = 0
        self.extend_timeout_calls: list[object] = []
        self.extend_timeout_side_effects: list[object] = []
        self.wait_for_status_calls: list[tuple[object, object, object]] = []
        self.wait_for_status_side_effects: list[object] = []

    def _close(self) -> None:
        self.closed += 1

    def refresh(self) -> None:
        self.refresh_calls += 1

    def extend_timeout(self, duration) -> None:
        self.extend_timeout_calls.append(duration)
        if self.extend_timeout_side_effects:
            effect = self.extend_timeout_side_effects.pop(0)
            if isinstance(effect, Exception):
                raise effect
            if callable(effect):
                effect(duration)

    def wait_for_status(self, status: _FakeSandboxStatus | str, *, timeout, poll_interval) -> None:
        self.wait_for_status_calls.append((status, timeout, poll_interval))
        if self.wait_for_status_side_effects:
            effect = self.wait_for_status_side_effects.pop(0)
            if isinstance(effect, Exception):
                raise effect
            if callable(effect):
                effect(status, timeout, poll_interval)
                return
        self.status = _FakeSandboxStatus(status)

    def run_command(self, cmd: str, args: list[str] | None = None, **kwargs):
        args = list(args or [])
        self.run_command_calls.append((cmd, args, kwargs))
        if self.run_command_side_effects:
            effect = self.run_command_side_effects.pop(0)
            if isinstance(effect, Exception):
                raise effect
            if callable(effect):
                return effect(cmd, args, kwargs)
            return effect
        script = args[1] if len(args) > 1 else ""
        if 'printf %s "$HOME"' in script:
            return _FakeRunResult(self.home)
        return _FakeRunResult("")

    def write_files(self, files: list[dict[str, object]]) -> None:
        self.write_files_calls.append(files)
        if self.write_files_side_effects:
            effect = self.write_files_side_effects.pop(0)
            if isinstance(effect, Exception):
                raise effect
            if callable(effect):
                effect(files)

    def download_file(self, remote_path: str, local_path) -> str:
        destination = Path(local_path)
        self.download_file_calls.append((remote_path, destination))
        if self.download_file_side_effects:
            effect = self.download_file_side_effects.pop(0)
            if isinstance(effect, Exception):
                raise effect
            if callable(effect):
                return effect(remote_path, destination)
        destination.write_bytes(self.download_file_content)
        return str(destination.resolve())

    def stop(self, *args, **kwargs) -> None:
        self.stop_calls.append((args, kwargs))

    def snapshot(self, *args, **kwargs):
        self.snapshot_calls.append((args, kwargs))
        if self.snapshot_side_effects:
            effect = self.snapshot_side_effects.pop(0)
            if isinstance(effect, Exception):
                raise effect
            if callable(effect):
                return effect(*args, **kwargs)
            if isinstance(effect, str):
                return _FakeSnapshot(effect)
            return effect
        return _FakeSnapshot(self.snapshot_id)


@dataclass(frozen=True)
class _FakeResources:
    vcpus: float | None = None
    memory: int | None = None


@dataclass(frozen=True)
class _FakeWriteFile:
    path: str
    content: bytes


class _FakeSDK:
    def __init__(self):
        self.create_kwargs: list[dict[str, object]] = []
        self.create_side_effects: list[object] = []
        self.sandboxes: list[_FakeSandbox] = []

    @property
    def current(self) -> _FakeSandbox:
        return self.sandboxes[-1]

    def create(self, **kwargs):
        self.create_kwargs.append(kwargs)
        if self.create_side_effects:
            effect = self.create_side_effects.pop(0)
            if isinstance(effect, Exception):
                raise effect
            if isinstance(effect, _FakeSandbox):
                self.sandboxes.append(effect)
                return effect
        sandbox = _FakeSandbox()
        self.sandboxes.append(sandbox)
        return sandbox


def _cwd_result(body: str = "", *, cwd: str = "/vercel/sandbox", exit_code: int = 0):
    def _result(_cmd: str, args: list[str], _kwargs: dict):
        script = args[1] if len(args) > 1 else ""
        script = script.replace("''", "")  # the wrapper spells its marker in two quoted halves
        match = re.search(r"__HERMES_CWD_[A-Za-z0-9]+__", script)
        marker = match.group(0) if match else "__HERMES_CWD_MISSING__"
        prefix = f"{body}\n\n" if body else "\n"
        return _FakeRunResult(f"{prefix}{marker}{cwd}{marker}\n", exit_code)

    return _result


def _tar_bytes(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for name, content in entries.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


@pytest.fixture()
def vercel_sdk(monkeypatch):
    fake_sdk = _FakeSDK()
    sandbox_mod = types.ModuleType("vercel.sandbox")
    sandbox_mod.Sandbox = types.SimpleNamespace(create=fake_sdk.create)
    sandbox_mod.Resources = _FakeResources
    sandbox_mod.WriteFile = _FakeWriteFile
    sandbox_mod.SandboxStatus = _FakeSandboxStatus

    vercel_mod = types.ModuleType("vercel")
    vercel_mod.sandbox = sandbox_mod

    monkeypatch.setitem(sys.modules, "vercel", vercel_mod)
    monkeypatch.setitem(sys.modules, "vercel.sandbox", sandbox_mod)
    return fake_sdk


@pytest.fixture()
def vercel_module(vercel_sdk, monkeypatch):
    monkeypatch.setattr("terminal_backends.environment.is_interrupted", lambda: False)
    monkeypatch.setattr("terminal_backends.credential_files.get_credential_file_mounts", list)
    monkeypatch.setattr("terminal_backends.credential_files.iter_skills_files", lambda **kwargs: [])
    monkeypatch.setattr("terminal_backends.credential_files.iter_cache_files", lambda **kwargs: [])

    module = importlib.import_module("terminal_backends.vercel_sandbox")
    module = importlib.reload(module)
    # These tests fully fake the vercel SDK via sys.modules (vercel_sdk
    # fixture) — the real package is never exercised, so the lazy-install
    # probe must not run: _ensure_vercel_sdk checks installed DISTRIBUTION
    # metadata (not sys.modules), and on a host without the vercel dist +
    # with lazy installs disabled (any hermetic env) it raises ImportError
    # before the fake SDK is ever reached. 16 tests failed exactly this way
    # in CI while passing on dev boxes that happened to have vercel==0.7.2
    # installed.
    monkeypatch.setattr(module, "_ensure_vercel_sdk", lambda: None)
    return module


@pytest.fixture()
def make_env(vercel_module, request):
    envs = []

    def _cleanup_envs():
        for env in envs:
            env._sync_manager = None
            env.cleanup()

    request.addfinalizer(_cleanup_envs)

    def _factory(**kwargs):
        kwargs.setdefault("runtime", "node22")
        kwargs.setdefault("cwd", vercel_module.DEFAULT_VERCEL_CWD)
        kwargs.setdefault("timeout", 30)
        kwargs.setdefault("task_id", "task-123")
        env = vercel_module.VercelSandboxEnvironment(**kwargs)
        envs.append(env)
        return env

    return _factory


class TestStartup:
    def test_default_cwd_tracks_remote_workspace_root(self, make_env, vercel_sdk):
        sandbox = _FakeSandbox(cwd="/workspace")
        vercel_sdk.create_side_effects.append(sandbox)

        env = make_env()

        assert env.cwd == "/workspace"

    def test_tilde_cwd_resolves_against_remote_home(self, make_env, vercel_sdk):
        sandbox = _FakeSandbox(home="/home/custom")
        vercel_sdk.create_side_effects.append(sandbox)

        env = make_env(cwd="~")

        assert env.cwd == "/home/custom"

    def test_pending_sandbox_timeout_raises_descriptive_error(
        self, make_env, vercel_sdk
    ):
        sandbox = _FakeSandbox(status=_FakeSandboxStatus.PENDING)
        sandbox.wait_for_status_side_effects.append(TimeoutError("still pending"))
        vercel_sdk.create_side_effects.append(sandbox)

        with pytest.raises(RuntimeError, match="Sandbox did not reach running state"):
            make_env()


class TestFileSync:
    def test_initial_sync_uploads_managed_files_under_remote_home(
        self, make_env, vercel_sdk, monkeypatch, tmp_path
    ):
        src = tmp_path / "token.txt"
        src.write_text("secret-token")
        monkeypatch.setattr(
            "terminal_backends.credential_files.get_credential_file_mounts",
            lambda: [
                {
                    "host_path": str(src),
                    "container_path": "/root/.hermes/credentials/token.txt",
                }
            ],
        )
        monkeypatch.setattr("terminal_backends.credential_files.iter_skills_files", lambda **kwargs: [])
        monkeypatch.setattr("terminal_backends.credential_files.iter_cache_files", lambda **kwargs: [])

        make_env()

        uploaded = vercel_sdk.current.write_files_calls[0]
        assert uploaded == [
            {
                "path": "/home/vercel/.hermes/credentials/token.txt",
                "content": b"secret-token",
            }
        ]

    def test_execute_resyncs_changed_managed_files(
        self, make_env, vercel_sdk, monkeypatch, tmp_path
    ):
        src = tmp_path / "token.txt"
        src.write_text("secret-token")
        monkeypatch.setattr(
            "terminal_backends.credential_files.get_credential_file_mounts",
            lambda: [
                {
                    "host_path": str(src),
                    "container_path": "/root/.hermes/credentials/token.txt",
                }
            ],
        )
        monkeypatch.setattr("terminal_backends.credential_files.iter_skills_files", lambda **kwargs: [])
        monkeypatch.setattr("terminal_backends.credential_files.iter_cache_files", lambda **kwargs: [])

        env = make_env()
        src.write_text("updated-secret-token")
        monkeypatch.setenv("HERMES_FORCE_FILE_SYNC", "1")
        vercel_sdk.current.run_command_side_effects.append(_cwd_result("hello"))

        result = env.execute("echo hello")

        assert result["output"] == "hello\n"
        assert result["returncode"] == 0
        assert vercel_sdk.current.write_files_calls[-1] == [
            {
                "path": "/home/vercel/.hermes/credentials/token.txt",
                "content": b"updated-secret-token",
            }
        ]

    def test_cleanup_syncs_back_snapshots_closes_and_is_idempotent(
        self, make_env, vercel_module, vercel_sdk, monkeypatch, tmp_path
    ):
        hermes_home = tmp_path / ".hermes"
        monkeypatch.setenv("HERMES_HOME", str(hermes_home))
        src = tmp_path / "token.txt"
        src.write_text("host-token")
        monkeypatch.setattr(
            "terminal_backends.credential_files.get_credential_file_mounts",
            lambda: [
                {
                    "host_path": str(src),
                    "container_path": "/root/.hermes/credentials/token.txt",
                }
            ],
        )
        monkeypatch.setattr(
            "terminal_backends.credential_files.iter_skills_files",
            lambda **kwargs: [],
        )
        monkeypatch.setattr(
            "terminal_backends.credential_files.iter_cache_files",
            lambda **kwargs: [],
        )
        env = make_env()
        sandbox = vercel_sdk.current
        sandbox.snapshot_id = "snap_cleanup"
        vercel_sdk.current.download_file_content = _tar_bytes(
            {
                "home/vercel/.hermes/credentials/token.txt": b"remote-token",
                "home/vercel/.hermes/credentials/new.txt": b"new-remote",
                "home/vercel/.hermes/unmapped/skip.txt": b"skip",
            }
        )

        env.cleanup()
        env.cleanup()

        # The remote tar must skip live sockets (gateway.sock) instead of failing the download.
        tar_scripts = [args[1] for cmd, args, _ in sandbox.run_command_calls
                       if cmd == "bash" and args and args[1].startswith("tar cf ")]
        assert tar_scripts and all("--exclude='*.sock'" in script for script in tar_scripts)

        # Credential mounts are upload-only since bcfc7458fa ("fix remote
        # sync-back credential overwrite"): the sandbox must never rewrite a
        # host credential file, so token.txt keeps its host content, and the
        # credential mapping cannot serve as an inference anchor for new
        # remote files either — new.txt/skip.txt stay remote-only.
        assert src.read_text() == "host-token"
        assert not (tmp_path / "new.txt").exists()
        assert not (tmp_path / "skip.txt").exists()
        assert len(sandbox.snapshot_calls) == 1
        assert len(sandbox.stop_calls) == 1  # always stop after snapshot to avoid resource leaks
        assert sandbox.closed == 1
        assert vercel_module._load_snapshots() == {"task-123": "snap_cleanup"}

    def test_cleanup_sync_back_failure_from_download_does_not_block_snapshot(
        self, make_env, vercel_sdk, monkeypatch, tmp_path
    ):
        src = tmp_path / "token.txt"
        src.write_text("host-token")
        monkeypatch.setattr(
            "terminal_backends.credential_files.get_credential_file_mounts",
            lambda: [
                {
                    "host_path": str(src),
                    "container_path": "/root/.hermes/credentials/token.txt",
                }
            ],
        )
        monkeypatch.setattr(
            "terminal_backends.credential_files.iter_skills_files",
            lambda **kwargs: [],
        )
        monkeypatch.setattr(
            "terminal_backends.credential_files.iter_cache_files",
            lambda **kwargs: [],
        )
        env = make_env()
        sandbox = vercel_sdk.current
        sandbox.run_command_side_effects.extend(
            [
                _FakeRunResult("tar failed", exit_code=2),
                _FakeRunResult(""),
                _FakeRunResult("tar failed", exit_code=2),
                _FakeRunResult(""),
                _FakeRunResult("tar failed", exit_code=2),
                _FakeRunResult(""),
            ]
        )
        monkeypatch.setattr("terminal_backends.file_sync.time.sleep", lambda _delay: None)

        env.cleanup()

        assert src.read_text() == "host-token"
        assert len(sandbox.snapshot_calls) == 1
        assert sandbox.closed == 1
        assert len(sandbox.download_file_calls) == 0


class TestExecute:

    @pytest.mark.parametrize(
        ("make_unhealthy", "label"),
        [
            (
                lambda sandbox: setattr(
                    sandbox, "status", _FakeSandboxStatus.STOPPED
                ),
                "terminal state",
            ),
            (
                lambda sandbox: setattr(
                    sandbox,
                    "refresh",
                    lambda: (_ for _ in ()).throw(RuntimeError("refresh failed")),
                ),
                "refresh failure",
            ),
        ],
        ids=["terminal-state", "refresh-failure"],
    )
    def test_execute_recreates_unhealthy_sandbox_before_running_command(
        self, make_env, vercel_sdk, make_unhealthy, label
    ):
        env = make_env()
        original = vercel_sdk.current
        make_unhealthy(original)

        replacement = _FakeSandbox()
        replacement.run_command_side_effects.extend(
            [
                _FakeRunResult(replacement.home),
                _cwd_result("hello"),
            ]
        )
        vercel_sdk.create_side_effects.append(replacement)

        result = env.execute("echo hello")

        assert result["output"] == "hello\n", label
        assert result["returncode"] == 0, label
        assert original.closed == 1
        assert vercel_sdk.current is replacement

    def test_run_bash_handle_uses_captured_sandbox_for_exec_and_cancel(
        self, make_env
    ):
        env = make_env()
        original = env._sandbox
        assert original is not None
        replacement = _FakeSandbox()
        started = threading.Event()
        release = threading.Event()

        def blocking_command(_cmd: str, _args: list[str], _kwargs: dict):
            started.set()
            release.wait(timeout=5)
            return _FakeRunResult("done")

        original.run_command_side_effects.append(blocking_command)

        handle = env._run_bash("echo done")
        assert started.wait(timeout=1)

        env._sandbox = replacement
        handle.kill()
        release.set()

        assert handle.wait(timeout=2) == 0
        assert len(original.stop_calls) == 1
        assert replacement.stop_calls == []
        cmd, args, kwargs = original.run_command_calls[-1]
        assert cmd == "bash"
        assert args == ["-c", "echo done"]
        assert kwargs["cwd"] == "/vercel/sandbox"


    def test_payload_stdin_is_staged_byte_exact_not_in_argv(self, make_env):
        env = make_env()
        sandbox = env._sandbox
        raw = (b"A" * (160 * 1024)) + b"\x00\xff\xfeTAIL"
        writes_before = len(sandbox.write_files_calls)

        handle = env._run_bash("cat > /tmp/out", stdin_data=raw.decode("utf-8", "surrogateescape"))

        assert handle.wait(timeout=2) == 0
        (staged,) = sandbox.write_files_calls[writes_before]
        assert staged["content"] == raw
        assert staged["mode"] == 0o600
        cmd, args, _ = sandbox.run_command_calls[-1]
        assert cmd == "bash" and args[0] == "-c"
        assert args[1].startswith(f"exec 0< {staged['path']} || exit $?\n")
        assert args[1].endswith("\ncat > /tmp/out")
        assert "AAAAAAAAAAAAAAAA" not in " ".join(args)


class TestSnapshotPersistence:
    def test_create_restores_from_saved_snapshot(
        self, make_env, vercel_module, vercel_sdk, monkeypatch, tmp_path
    ):
        hermes_home = tmp_path / ".hermes"
        monkeypatch.setenv("HERMES_HOME", str(hermes_home))
        vercel_module._store_snapshot("task-123", "snap_saved")
        restored = _FakeSandbox(cwd="/restored")
        vercel_sdk.create_side_effects.append(restored)

        env = make_env()

        assert env.cwd == "/restored"
        assert vercel_sdk.create_kwargs[0]["source"] == {
            "type": "snapshot",
            "snapshot_id": "snap_saved",
        }
        assert vercel_module._load_snapshots() == {"task-123": "snap_saved"}

    def test_restore_failure_prunes_snapshot_and_falls_back_to_fresh_sandbox(
        self, make_env, vercel_module, vercel_sdk, monkeypatch, tmp_path
    ):
        hermes_home = tmp_path / ".hermes"
        monkeypatch.setenv("HERMES_HOME", str(hermes_home))
        vercel_module._store_snapshot("task-123", "snap_stale")
        fresh = _FakeSandbox(cwd="/fresh")
        vercel_sdk.create_side_effects.extend(
            [RuntimeError("snapshot missing"), fresh]
        )

        env = make_env()

        assert env.cwd == "/fresh"
        assert vercel_sdk.create_kwargs[0]["source"] == {
            "type": "snapshot",
            "snapshot_id": "snap_stale",
        }
        assert "source" not in vercel_sdk.create_kwargs[1]
        assert vercel_module._load_snapshots() == {}

    def test_cleanup_stops_when_snapshot_fails_without_storing_metadata(
        self, make_env, vercel_module, vercel_sdk, monkeypatch, tmp_path
    ):
        hermes_home = tmp_path / ".hermes"
        monkeypatch.setenv("HERMES_HOME", str(hermes_home))
        env = make_env()
        sandbox = vercel_sdk.current
        sandbox.snapshot_side_effects.append(RuntimeError("snapshot failed"))

        env.cleanup()

        assert len(sandbox.snapshot_calls) == 1
        assert len(sandbox.stop_calls) == 1
        assert sandbox.closed == 1
        assert vercel_module._load_snapshots() == {}

    def test_cleanup_stops_when_saving_the_snapshot_id_fails(
        self, make_env, vercel_module, vercel_sdk, monkeypatch, tmp_path
    ):
        """snapshot() already stopped the sandbox; a failed metadata write must not raise out of
        cleanup (teardown would then leave the closed env's background processes unsettled)."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
        env = make_env()
        sandbox = vercel_sdk.current

        def disk_full(*_a, **_k):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(vercel_module, "_store_snapshot", disk_full)

        env.cleanup()

        assert len(sandbox.snapshot_calls) == 1
        assert len(sandbox.stop_calls) == 1
        assert sandbox.closed == 1

    def test_non_persistent_cleanup_stops_without_snapshot(
        self, make_env, vercel_module, vercel_sdk, monkeypatch, tmp_path
    ):
        hermes_home = tmp_path / ".hermes"
        monkeypatch.setenv("HERMES_HOME", str(hermes_home))
        env = make_env(persistent_filesystem=False)
        sandbox = vercel_sdk.current

        env.cleanup()

        assert sandbox.snapshot_calls == []
        assert len(sandbox.stop_calls) == 1
        assert sandbox.closed == 1
        assert vercel_module._load_snapshots() == {}

    def test_persistent_cleanup_without_task_id_stops_without_snapshot(
        self, make_env, vercel_module, vercel_sdk, monkeypatch, tmp_path
    ):
        hermes_home = tmp_path / ".hermes"
        monkeypatch.setenv("HERMES_HOME", str(hermes_home))
        env = make_env(task_id="")
        sandbox = vercel_sdk.current

        env.cleanup()

        assert sandbox.snapshot_calls == []
        assert len(sandbox.stop_calls) == 1
        assert sandbox.closed == 1
        assert vercel_module._load_snapshots() == {}


class TestCleanup:
    def test_cleanup_continues_when_sync_back_raises(self, make_env, vercel_sdk):
        env = make_env()
        sandbox = vercel_sdk.current

        class FailingSyncManager:
            def sync_back(self):
                raise RuntimeError("download failed")

        env._sync_manager = FailingSyncManager()

        env.cleanup()

        assert len(sandbox.snapshot_calls) == 1
        assert sandbox.closed == 1


class TestImageSelection:
    def test_image_by_default_runtime_only_when_pinned_and_neither_on_restore(
        self, make_env, vercel_module, vercel_sdk, monkeypatch, tmp_path
    ):
        """Vercel deprecated runtimes and rejects runtime+image together and runtime with a snapshot
        source, so: fresh sandbox -> image only; legacy runtime pin -> runtime only; restore -> neither."""
        from hermes_cli.config_defaults import DEFAULT_VERCEL_IMAGE

        make_env(runtime=None)
        make_env(runtime=None, image="vercel/sandbox/python:3.14")
        make_env(runtime="node22", image="vercel/sandbox/python:3.14")
        fresh, custom, pinned = vercel_sdk.create_kwargs[-3:]
        assert (fresh["image"], fresh["runtime"]) == (DEFAULT_VERCEL_IMAGE, None)
        assert (custom["image"], custom["runtime"]) == ("vercel/sandbox/python:3.14", None)
        assert (pinned["image"], pinned["runtime"]) == (None, "node22")

        monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
        vercel_module._store_snapshot("task-123", "snap_saved")
        make_env(runtime="node22")
        restore = vercel_sdk.create_kwargs[-1]
        assert restore["source"]["snapshot_id"] == "snap_saved"
        assert "runtime" not in restore and "image" not in restore

class _FakeHttpResponse:
    def __init__(self, status_code: int = 200, payload: dict | None = None):
        self.status_code = status_code
        self._payload = payload or {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> dict:
        return self._payload


class TestOwnerTags:
    """Every sandbox is tagged AT CREATION with the owning profile and the card id, so a box can
    always be attributed and the sweeper never has to bucket a new one as ``untagged``."""

    def test_tags_carry_profile_task_and_session(self, vercel_module, monkeypatch, tmp_path):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profiles" / "oap-worker"))
        monkeypatch.setenv("HERMES_SESSION_ID", "local-abc123")
        monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)

        tags = vercel_module._owner_tags("t_ab9a3e80")

        assert tags["hermes"] == "sandbox"
        assert tags["hermes_profile"] == "oap-worker"
        assert tags["hermes_task"] == "t_ab9a3e80"
        assert tags["hermes_session"] == "local-abc123"

    def test_the_card_id_wins_over_the_env_cache_key(self, vercel_module, monkeypatch, tmp_path):
        """A kanban worker's env is cached under a resolved key (``default``), which is not the card:
        the tag must name the card, so the sweeper can report which lane leaked which card."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profiles" / "worker"))
        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_ab9a3e80")

        tags = vercel_module._owner_tags("default")

        assert tags["hermes_task"] == "t_ab9a3e80"

    def test_a_default_key_never_becomes_a_card_tag(self, vercel_module, monkeypatch, tmp_path):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profiles" / "worker"))
        monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)

        assert "hermes_task" not in vercel_module._owner_tags("default")

    def test_tag_values_are_sanitised_and_bounded(self, vercel_module, monkeypatch, tmp_path):
        """A tag Vercel rejects would fail the create, so values must be legal before they are sent."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profiles" / "worker"))
        monkeypatch.setenv("HERMES_SESSION_ID", "bad value/with\"quotes\"" + "x" * 200)

        tags = vercel_module._owner_tags("card with spaces")

        assert tags["hermes_task"] == "cardwithspaces"
        assert " " not in tags["hermes_session"] and '"' not in tags["hermes_session"]
        assert len(tags["hermes_session"]) <= 256

    def test_owner_tags_keep_a_70_char_session_id_untruncated(self, vercel_module, monkeypatch, tmp_path):
        """The sweeper matches on the FULL session id (70 chars: local- + 64 hex); a silent
        60-char cut made every owner-liveness lookup miss (measured live 2026-12-20)."""
        session = "local-" + "a" * 64
        assert len(session) == 70
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profiles" / "ms-worker"))
        monkeypatch.setenv("HERMES_SESSION_ID", session)
        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_cardreap")

        tags = vercel_module._owner_tags("default")

        assert tags == {
            "hermes": "sandbox",
            "hermes_profile": "ms-worker",
            "hermes_task": "t_cardreap",
            "hermes_session": session,
        }

    def test_owner_tags_sanitise_and_never_cut_an_over_limit_value(self, vercel_module, monkeypatch, tmp_path):
        """A value past Vercel's 256-char tag limit becomes the deterministic derived key
        h+sha256[:32] instead of a silent prefix cut."""
        long_session = "local-" + "b" * 300
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profiles" / "ms-worker"))
        monkeypatch.setenv("HERMES_SESSION_ID", long_session)
        monkeypatch.setenv("HERMES_KANBAN_TASK", "t card/with spaces!")

        tags = vercel_module._owner_tags("default")

        assert tags["hermes_session"] == "h" + hashlib.sha256(long_session.encode()).hexdigest()[:32]
        assert len(tags["hermes_session"]) == 33
        assert tags["hermes_task"] == "tcardwithspaces"

    def test_owner_tags_drop_non_ascii_characters(self, vercel_module, monkeypatch, tmp_path):
        """str.isalnum() accepts Unicode letters, so the sanitiser must be ASCII-only:
        the tag charset is [A-Za-z0-9-_.:], and a non-ASCII tag Vercel rejects would fail the create."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profiles" / "wörker"))
        monkeypatch.setenv("HERMES_SESSION_ID", "local-éàü123")
        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_café_任务")

        tags = vercel_module._owner_tags("default")

        assert tags["hermes_profile"] == "wrker"
        assert tags["hermes_session"] == "local-123"
        assert tags["hermes_task"] == "t_caf"
        assert all(ch.isascii() for value in tags.values() for ch in value)

    def test_creation_tags_the_sandbox_before_it_is_used(
        self, make_env, vercel_module, vercel_sdk, monkeypatch, tmp_path
    ):
        """The tag call happens right after create and before the first command, so a turn that
        crashes later still leaves an attributable box."""
        calls = []

        def fake_api_call(label, method, path, *, json_body=None):
            calls.append((label, method, path, json_body))
            return _FakeHttpResponse()

        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profiles" / "worker"))
        monkeypatch.setenv("HERMES_SESSION_ID", "local-tagprobe")
        monkeypatch.setattr(vercel_module, "_sandbox_api_call", fake_api_call)

        make_env(task_id="t_ab9a3e80")
        sandbox = vercel_sdk.current

        assert calls and calls[0][1] == "PATCH"
        assert calls[0][2] == "/v2/sandboxes/sb-123"
        assert calls[0][3]["tags"]["hermes_task"] == "t_ab9a3e80"
        assert calls[0][3]["tags"]["hermes_profile"] == "worker"
        # Tagged before the first command ran (the cwd/home probes are commands).
        assert sandbox.run_command_calls

    def test_a_failed_tag_does_not_fail_the_create(
        self, make_env, vercel_module, monkeypatch, tmp_path
    ):
        """Attribution is important, a working sandbox is more important: a tag failure warns."""
        def failing_api_call(label, method, path, *, json_body=None):
            raise RuntimeError("tag API down")

        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profiles" / "worker"))
        monkeypatch.setattr(vercel_module, "_sandbox_api_call", failing_api_call)

        env = make_env(task_id="t_ab9a3e80")  # must not raise
        assert env._sandbox is not None


class TestPersistentPin:
    """Every create pins the persistence flag on the same post-create ``PATCH v2/sandboxes/{name}``
    as the owner tags: the 0.7.2 SDK has no ``persistent`` kwarg on ``Sandbox.create``, so relying
    on the platform default let an ephemeral box leave an automatic snapshot on every stop (19
    leftovers / 16.58 GB → HTTP 402 snapshot-quota incident on 2026-10-29)."""

    @pytest.mark.parametrize(("persistent_filesystem", "expected"), [(False, False), (True, True)])
    def test_create_pins_persistent_in_the_tag_patch(
        self, make_env, vercel_module, vercel_sdk, monkeypatch, tmp_path,
        persistent_filesystem, expected,
    ):
        calls = []

        def fake_api_call(label, method, path, *, json_body=None):
            calls.append((label, method, path, json_body))
            return _FakeHttpResponse()

        monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
        monkeypatch.setattr(vercel_module, "_sandbox_api_call", fake_api_call)

        make_env(task_id="t_ab9a3e80", persistent_filesystem=persistent_filesystem)

        patches = [c for c in calls if c[1] == "PATCH" and c[2] == "/v2/sandboxes/sb-123"]
        assert len(patches) == 1  # one PATCH: the pin rides the tag call, no extra latency
        body = patches[0][3]
        assert body["persistent"] is expected
        assert isinstance(body["persistent"], bool)
        assert body["tags"]["hermes_task"] == "t_ab9a3e80"

    def test_a_failed_patch_warns_about_the_missing_pin_distinctly_from_the_tags(
        self, make_env, vercel_module, monkeypatch, tmp_path, caplog
    ):
        def failing_api_call(label, method, path, *, json_body=None):
            raise RuntimeError("tag API down")

        monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
        monkeypatch.setattr(vercel_module, "_sandbox_api_call", failing_api_call)

        with caplog.at_level("WARNING", logger="terminal_backends.vercel_sandbox"):
            env = make_env(task_id="t_ab9a3e80", persistent_filesystem=False)

        assert env._sandbox is not None  # best-effort: a failed pin never fails the turn
        warnings = [record.getMessage() for record in caplog.records]
        assert any("WITHOUT tags" in message for message in warnings)
        assert any("NOT pinned persistent=False" in message for message in warnings)

    def test_direct_tag_call_without_a_pin_keeps_the_old_body(self, vercel_module, monkeypatch):
        calls = []

        def fake_api_call(label, method, path, *, json_body=None):
            calls.append((label, method, path, json_body))
            return _FakeHttpResponse()

        monkeypatch.setattr(vercel_module, "_sandbox_api_call", fake_api_call)
        sandbox = SimpleNamespace(sandbox=SimpleNamespace(id="sb-direct"))

        assert vercel_module._tag_sandbox(sandbox, {"hermes": "sandbox"}) is True
        assert calls == [("tag sandbox", "PATCH", "/v2/sandboxes/sb-direct",
                          {"tags": {"hermes": "sandbox"}})]


class TestRetireAtTeardown:
    """A worker retires its own sandbox at the end of its turn: cleanup stops AND destroys it."""

    def test_cleanup_destroys_the_sandbox_object(
        self, make_env, vercel_module, vercel_sdk, monkeypatch, tmp_path
    ):
        calls = []

        def fake_api_call(label, method, path, *, json_body=None):
            calls.append((label, method, path))
            return _FakeHttpResponse()

        monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
        monkeypatch.setattr(vercel_module, "_sandbox_api_call", fake_api_call)
        env = make_env(task_id="task-123")
        sandbox = vercel_sdk.current

        env.cleanup()

        assert len(sandbox.stop_calls) == 1
        destroy = [c for c in calls if c[0] == "destroy sandbox"]
        assert destroy and destroy[0][1] == "DELETE" and destroy[0][2] == "/v2/sandboxes/sb-123"

    def test_destroy_404_counts_as_gone(self, vercel_module, monkeypatch):
        """A box already reclaimed by the sweeper is gone, not a teardown failure."""
        def not_found(label, method, path, *, json_body=None):
            raise FileNotFoundError("404")

        monkeypatch.setattr(vercel_module, "_sandbox_api_call", not_found)
        sandbox = SimpleNamespace(sandbox=SimpleNamespace(id="sb-404"))
        assert vercel_module._destroy_sandbox(sandbox) is True

    def test_destroy_failure_warns_but_does_not_raise(self, vercel_module, monkeypatch):
        """A failed destroy is a billable leftover the sweeper reclaims, never a broken cleanup."""
        def failing(label, method, path, *, json_body=None):
            raise RuntimeError("api down")

        monkeypatch.setattr(vercel_module, "_sandbox_api_call", failing)
        sandbox = SimpleNamespace(sandbox=SimpleNamespace(id="sb-x"))
        assert vercel_module._destroy_sandbox(sandbox) is False

    def test_recreate_destroys_the_abandoned_sandbox(
        self, make_env, vercel_module, vercel_sdk, monkeypatch, tmp_path
    ):
        """A refresh failure abandons the old box: leaving it behind is the same leak."""
        calls = []

        def fake_api_call(label, method, path, *, json_body=None):
            calls.append((label, method, path))
            return _FakeHttpResponse()

        monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
        monkeypatch.setattr(vercel_module, "_sandbox_api_call", fake_api_call)
        env = make_env(task_id="task-123")
        first = vercel_sdk.current
        first.refresh = lambda: (_ for _ in ()).throw(RuntimeError("refresh failed"))

        env._ensure_sandbox_ready()

        assert [c[0] for c in calls].count("destroy sandbox") >= 1
        assert vercel_sdk.current is not first

    def test_cleanup_keeps_a_persistent_tasks_restore_point(
        self, make_env, vercel_module, vercel_sdk, monkeypatch, tmp_path
    ):
        """destroy() keeps snapshots, so the stop snapshot a persistent task restores from survives."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
        monkeypatch.setattr(vercel_module, "_sandbox_api_call",
                            lambda *a, **k: _FakeHttpResponse())
        env = make_env(task_id="task-123", persistent_filesystem=True)
        sandbox = vercel_sdk.current
        sandbox.snapshot_id = "snap_keep"

        env.cleanup()

        assert vercel_module._load_snapshots() == {"task-123": "snap_keep"}


class TestSandboxTimeoutAndExtension:
    """Sandbox total TTL is decoupled from per-command ``timeout`` (default 45m, not 5m)
    and proactively extended via ``sandbox.extend_timeout()`` before expiry."""

    def test_default_ttl_is_45_minutes_even_when_command_timeout_is_180s(
        self, make_env, vercel_sdk, monkeypatch
    ):
        monkeypatch.delenv("VERCEL_SANDBOX_TIMEOUT", raising=False)

        env = make_env(timeout=180)

        assert env.timeout == 180
        assert vercel_sdk.create_kwargs[-1]["timeout"] == timedelta(seconds=2700)

    def test_custom_sandbox_timeout_and_minimum_floor(self, make_env, vercel_sdk, monkeypatch):
        monkeypatch.delenv("VERCEL_SANDBOX_TIMEOUT", raising=False)

        env_custom = make_env(timeout=180, sandbox_timeout=1800)
        assert env_custom.timeout == 180
        assert vercel_sdk.create_kwargs[-1]["timeout"] == timedelta(seconds=1800)

        env_floor = make_env(timeout=180, sandbox_timeout=60)
        assert vercel_sdk.create_kwargs[-1]["timeout"] == timedelta(seconds=300)
        assert env_floor._sandbox_timeout_seconds == 300

    def test_env_var_overrides_default_and_explicit_arg_overrides_env(
        self, make_env, vercel_sdk, monkeypatch
    ):
        monkeypatch.setenv("VERCEL_SANDBOX_TIMEOUT", "3600")
        make_env(timeout=180)
        assert vercel_sdk.create_kwargs[-1]["timeout"] == timedelta(seconds=3600)

        # Explicit sandbox_timeout beats VERCEL_SANDBOX_TIMEOUT.
        make_env(timeout=180, sandbox_timeout=1500)
        assert vercel_sdk.create_kwargs[-1]["timeout"] == timedelta(seconds=1500)

        # Unparseable env falls back safely to default 45 minutes.
        monkeypatch.setenv("VERCEL_SANDBOX_TIMEOUT", "not-a-number")
        make_env(timeout=180)
        assert vercel_sdk.create_kwargs[-1]["timeout"] == timedelta(seconds=2700)

    def test_terminal_sandbox_timeout_config_bridges_to_vercel_builder(
        self, vercel_module, vercel_sdk, monkeypatch
    ):
        from terminal_backends.lifecycle import _create_configured_env
        from tools.terminal_tool import _get_env_config

        monkeypatch.setenv("TERMINAL_ENV", "vercel_sandbox")
        monkeypatch.setenv("TERMINAL_TIMEOUT", "180")
        monkeypatch.setenv("TERMINAL_SANDBOX_TIMEOUT", "3300")
        monkeypatch.setenv("TERMINAL_LIFETIME_SECONDS", "3600")

        cfg = _get_env_config()
        assert cfg["sandbox_timeout"] == 3300
        env = _create_configured_env(
            cfg, "vercel_sandbox", image="", cwd=cfg["cwd"], timeout=cfg["timeout"],
            task_id="t-cfg", host_cwd=None,
        )
        try:
            assert env.timeout == 180
            assert env._hermes_lifetime_seconds == 3600
            assert vercel_sdk.create_kwargs[-1]["timeout"] == timedelta(seconds=3300)
        finally:
            env._sync_manager = None
            env.cleanup()

    def test_proactive_extend_timeout_fires_when_remaining_ttl_is_low(
        self, make_env, vercel_module, vercel_sdk, monkeypatch
    ):
        now = [1000.0]
        monkeypatch.setattr(vercel_module.time, "monotonic", lambda: now[0])
        monkeypatch.delenv("VERCEL_SANDBOX_TIMEOUT", raising=False)

        env = make_env(timeout=180)
        sandbox = vercel_sdk.current
        assert env._sandbox_expires_at == pytest.approx(1000.0 + 2700.0)

        # 10 min elapsed -> 35 min remaining (>= 20 min threshold): no extension yet.
        now[0] = 1600.0
        sandbox.run_command_side_effects.append(_cwd_result("ok-1"))
        res1 = env.execute("echo ok-1")
        assert res1["returncode"] == 0
        assert sandbox.extend_timeout_calls == []

        # 26 min elapsed -> 19 min remaining (< 20 min threshold): extends by 30 min.
        now[0] = 1000.0 + 1560.0
        sandbox.run_command_side_effects.append(_cwd_result("ok-2"))
        res2 = env.execute("echo ok-2")
        assert res2["returncode"] == 0
        assert sandbox.extend_timeout_calls == [timedelta(seconds=1800)]
        assert env._sandbox_expires_at == pytest.approx(1000.0 + 2700.0 + 1800.0)

        # Immediate next command has 49 min left -> no duplicate extension call.
        now[0] += 30.0
        sandbox.run_command_side_effects.append(_cwd_result("ok-3"))
        res3 = env.execute("echo ok-3")
        assert res3["returncode"] == 0
        assert len(sandbox.extend_timeout_calls) == 1

    def test_extend_timeout_failure_degrades_gracefully_with_cooldown(
        self, make_env, vercel_module, vercel_sdk, monkeypatch
    ):
        now = [2000.0]
        monkeypatch.setattr(vercel_module.time, "monotonic", lambda: now[0])
        monkeypatch.delenv("VERCEL_SANDBOX_TIMEOUT", raising=False)

        env = make_env(timeout=180)
        sandbox = vercel_sdk.current
        sandbox.extend_timeout_side_effects.append(RuntimeError("plan max duration reached"))

        # Low remaining TTL triggers extend_timeout, which raises, yet command still succeeds.
        now[0] = 2000.0 + 1600.0
        sandbox.run_command_side_effects.append(_cwd_result("still-works"))
        res1 = env.execute("echo still-works")
        assert res1["returncode"] == 0
        assert res1["output"] == "still-works\n"
        assert len(sandbox.extend_timeout_calls) == 1

        # Within the 300s failure cooldown, another command does not hammer extend_timeout.
        now[0] += 60.0
        sandbox.run_command_side_effects.append(_cwd_result("cooldown-ok"))
        res2 = env.execute("echo cooldown-ok")
        assert res2["returncode"] == 0
        assert len(sandbox.extend_timeout_calls) == 1

        # After cooldown lapses, it may retry cleanly.
        now[0] += 300.0
        sandbox.run_command_side_effects.append(_cwd_result("post-cooldown"))
        res3 = env.execute("echo post-cooldown")
        assert res3["returncode"] == 0
        assert len(sandbox.extend_timeout_calls) == 2

    def test_idle_reaper_honors_env_profile_lifetime_over_default(self, monkeypatch):
        """A sandbox created under a profile with lifetime_seconds=3600 survives a reaper tick
        using the default 300s lifetime (the daemon reaper thread runs outside profile scope)."""
        import time
        from terminal_backends import lifecycle
        from tools import terminal_tool

        cleaned: list[str] = []

        class _Env:
            def __init__(self, name: str, lifetime: int):
                self.name = name
                self._hermes_lifetime_seconds = lifetime

            def cleanup(self) -> None:
                cleaned.append(self.name)

        monkeypatch.setattr(terminal_tool, "_active_environments", {})
        monkeypatch.setattr(terminal_tool, "_last_activity", {})
        monkeypatch.setattr(terminal_tool, "_calls_in_flight", {})

        now = time.time()
        terminal_tool._active_environments["worker-sbx"] = _Env("worker-sbx", 3600)
        terminal_tool._last_activity["worker-sbx"] = now - 600  # 10 min idle (< 60 min)
        terminal_tool._active_environments["default-sbx"] = _Env("default-sbx", 300)
        terminal_tool._last_activity["default-sbx"] = now - 600  # 10 min idle (> 5 min)

        lifecycle._cleanup_inactive_envs(lifetime_seconds=300)

        assert cleaned == ["default-sbx"]
        assert "worker-sbx" in terminal_tool._active_environments

        # Once past 3600s idle, worker-sbx is reaped normally.
        terminal_tool._last_activity["worker-sbx"] = now - 3700
        lifecycle._cleanup_inactive_envs(lifetime_seconds=300)
        assert cleaned == ["default-sbx", "worker-sbx"]
        assert terminal_tool._active_environments == {}
