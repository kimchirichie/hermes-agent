"""Vercel Sandbox execution environment.

Runs commands in Vercel cloud sandboxes through the shared ``BaseEnvironment``
shell contract. With persistence enabled, task-scoped snapshot ids are stored
under ``HERMES_HOME`` and new sandboxes are restored from them on task reuse.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import math
import os
import shlex
import threading
import time
from datetime import timedelta
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from hermes_cli.config_defaults import DEFAULT_VERCEL_IMAGE
from hermes_constants import get_hermes_home, profile_name_for_home
from terminal_backends.config import parse_execution_time_limit, parse_snapshot_expiration
from terminal_backends.environment import BaseEnvironment, _update_json_store
from terminal_backends.environment_output import _ThreadedProcessHandle
from terminal_backends.file_sync import FileSyncManager, iter_sync_files, quoted_rm_command
from utils import read_json_or_empty

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from vercel.sandbox.sync import SandboxStatus, SyncSandbox, SyncSnapshot

DEFAULT_VERCEL_CWD = "/vercel/sandbox"
# Vercel's v2 sandbox tag-value limit, measured live 2026-12-20: 70- and 80-char
# values round-trip intact; >256 answers HTTP 400 "should NOT be longer than 256 characters".
_TAG_VALUE_MAX_LEN = 256
_DEFAULT_CONTAINER_DISK_MB = 51200
_CREATE_RETRY_ATTEMPTS = 3
_TRANSIENT_STATUS_CODES = frozenset({408, 425, 429, 500, 502, 503, 504})
_RUNNING_WAIT_TIMEOUT = timedelta(seconds=30)


def _ensure_vercel_sdk() -> None:
    """Lazy-install vercel SDK on demand. Idempotent."""
    # The SDK (>=0.7) ships default-on telemetry; Hermes policy is opt-in only, so disable it
    # before the SDK is imported. setdefault: an explicit user value is never overridden.
    os.environ.setdefault("VERCEL_TELEMETRY_DISABLED", "1")
    try:
        from pm import ensure_import as _lazy_ensure
    except ImportError:
        return  # pm unavailable — vercel's own import sites decide
    try:
        _lazy_ensure("vercel")
    except Exception as e:
        raise ImportError(str(e))
_VERCEL_CREDENTIAL_ENV = ("VERCEL_TOKEN", "VERCEL_PROJECT_ID", "VERCEL_TEAM_ID")


def _resolve_vercel_credentials() -> tuple[str, str, str]:
    """(token, team_id, project_id) for the profile serving THIS task.

    The vercel SDK reads these only from os.environ, but a multiplexing gateway keeps each
    profile's .env in a context-local secret scope and never writes it to os.environ (that
    would leak one profile's keys into another's turn). Resolve through the scope instead,
    and hand the values to the SDK as an explicit credentials factory (no os.environ write).
    """
    from agent.secret_scope import get_secret
    values = {name: (get_secret(name) or "").strip() for name in _VERCEL_CREDENTIAL_ENV}
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise RuntimeError(
            "Vercel sandbox credentials missing for this profile: set " + ", ".join(missing)
            + " in the profile's .env (names only; values are never logged)")
    return values["VERCEL_TOKEN"], values["VERCEL_TEAM_ID"], values["VERCEL_PROJECT_ID"]


def _make_vercel_client():
    """A SyncSandboxClient bound to this profile's credentials. Lazy, no I/O until first use."""
    from vercel.sandbox.sync import SandboxCredentials, SandboxServiceOptions, SyncSandboxClient
    token, team_id, project_id = _resolve_vercel_credentials()
    credentials = SandboxCredentials(token=token, team_id=team_id, project_id=project_id)
    return SyncSandboxClient.create(options=SandboxServiceOptions(credentials_factory=lambda: credentials))


_WRITE_RETRY_ATTEMPTS = 3
_RETRY_BACKOFF_STEP = timedelta(milliseconds=100)
_MIN_SANDBOX_TIMEOUT = timedelta(minutes=5)
# Vercel rejects any resource pair where memory != vcpus * 2048 (HTTP 400 bad_request).
_VERCEL_MEMORY_PER_VCPU_MB = 2048
_MIN_RUNNING_WAIT = timedelta(seconds=1)
_RUNNING_WAIT_POLL_INTERVAL = timedelta(milliseconds=250)
_STOP_TIMEOUT = timedelta(seconds=15)
_STOP_POLL_INTERVAL = timedelta(milliseconds=500)
_SNAPSHOT_STORE_NAME = "vercel_sandbox_snapshots.json"
_SETUP_SCRIPT_REMOTE = "/tmp/hermes_vercel_setup.sh"  # no-tmp: ok — a path inside the remote Vercel sandbox, not local scratch
_SETUP_OUTPUT_TAIL = 4000
DEFAULT_VERCEL_SETUP_TIMEOUT = 300


def _resolve_setup_script(raw: str) -> Path:
    """Absolute host path, or one resolved against the profile home."""
    path = Path(os.path.expanduser(raw.strip()))
    return path if path.is_absolute() else get_hermes_home() / path


def _tail_cap(text: str, limit: int | None) -> str:
    if not limit or len(text) <= limit:
        return text
    return "…(truncated)…\n" + text[-limit:]


@cache
def _transport_error_types() -> tuple[type[BaseException], ...]:
    """Network exceptions of every HTTP stack the SDK may raise from.

    vercel >= 0.12 moved the sandbox client from httpx to httpx2, a separate
    distribution whose exceptions do not subclass httpx's.
    """
    types: list[type[BaseException]] = [httpx.NetworkError, httpx.ProtocolError, httpx.ReadError]
    try:
        import httpx2
    except ImportError:
        return tuple(types)
    return (*types, httpx2.NetworkError, httpx2.ProtocolError, httpx2.ReadError)


def _is_transient_vercel_error(exc: BaseException) -> bool:
    """True when any exception in the cause/context chain looks retryable."""
    seen: set[int] = set()
    error: BaseException | None = exc
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        codes = (getattr(error, "status_code", None), getattr(getattr(error, "response", None), "status_code", None))
        status = next((c for c in codes if isinstance(c, int)), None)
        name = type(error).__name__.lower()
        if (status in _TRANSIENT_STATUS_CODES
                or isinstance(error, _transport_error_types())
                or "ratelimit" in name or "servererror" in name):
            return True
        error = error.__cause__ or error.__context__
    return False


def _retry_vercel_call(label: str, callback, *, attempts: int):
    for attempt in range(1, attempts + 1):
        try:
            return callback()
        except Exception as exc:
            if attempt >= attempts or not _is_transient_vercel_error(exc):
                raise
            logger.warning("Vercel: %s failed (%s); retrying %d/%d", label, exc, attempt, attempts)
            time.sleep(0.1 * attempt)


def _result_parts(result: Any) -> tuple[str, int]:
    """(output, returncode) from an SDK ``CompletedProcess``; tolerates raw strings.

    The 0.12 sync SDK returns stdout/stderr separately (no ``output()`` helper),
    so both streams are concatenated to keep the single-output contract.
    """
    if isinstance(result, str):
        return result, 0
    stdout, stderr = getattr(result, "stdout", None), getattr(result, "stderr", None)
    parts: list[str] = []
    for value in (stdout, stderr):
        if isinstance(value, bytes):
            value = value.decode("utf-8", errors="replace")
        if value:
            parts.append(str(value))
    exit_code = getattr(result, "returncode", None)
    return "".join(parts), (exit_code if isinstance(exit_code, int) else 1)


def _snapshot_store() -> Path:
    return get_hermes_home() / "vercel_sandbox_snapshots.json"


def _load_snapshots() -> dict:
    return read_json_or_empty(_snapshot_store())


def _store_snapshot(task_id: str, snapshot_id: str) -> None:
    if task_id and snapshot_id:
        _update_json_store(_snapshot_store(), lambda snapshots: snapshots.update({task_id: snapshot_id}))


def _delete_snapshot(task_id: str, snapshot_id: str) -> None:
    """Drop the stored id for ``task_id`` only if it still equals ``snapshot_id``."""
    def update(snapshots: dict) -> None:
        if task_id and snapshots.get(task_id) == snapshot_id:
            snapshots.pop(task_id)

    _update_json_store(_snapshot_store(), update)


def _extract_snapshot_id(snapshot: Any) -> str | None:
    """A snapshot id from an id string, an SDK object or a raw dict: attributes first, then keys."""
    if isinstance(snapshot, str):
        return snapshot or None
    getters = [lambda k: getattr(snapshot, k, None)] + ([snapshot.get] if isinstance(snapshot, dict) else [])
    candidates = (get(key) for get in getters for key in ("snapshot_id", "snapshotId", "id"))
    return next((v for v in candidates if isinstance(v, str) and v), None)


@cache
def _sandbox_status_type() -> type[SandboxStatus]:
    _ensure_vercel_sdk()
    from vercel.sandbox.sync import SandboxStatus
    return SandboxStatus


def _is_terminal(status: Any) -> bool:
    S = _sandbox_status_type()
    return status in {S.ABORTED, S.FAILED, S.STOPPED}


def _vercel_resources(cpu: float, memory: int) -> tuple[int | None, int | None]:
    """(vcpus, memory_mb) in the ONLY shape Vercel accepts: memory == vcpus * 2048.

    The shared Hermes defaults (``container_cpu: 1``, ``container_memory: 5120``) break that rule, and
    Vercel answers such a create with HTTP 400 ``resources.memory`` should equal ``resources.vcpus`` *
    2048 — so a profile with no explicit override could not start a sandbox at all (every existing
    vercel profile only worked because it overrode the pair). Keep the requested vCPU count and derive
    the memory Vercel insists on, naming the number in a warning: a silent substitution would look like
    a config that took effect.
    """
    vcpus = math.floor(cpu) if cpu and cpu > 0 else None
    memory_mb = int(memory) if memory and memory > 0 else None
    if vcpus is None and memory_mb is not None:
        # No vCPU count to derive from: honour the memory if it divides cleanly into vCPUs.
        if memory_mb % _VERCEL_MEMORY_PER_VCPU_MB == 0:
            vcpus = memory_mb // _VERCEL_MEMORY_PER_VCPU_MB
        else:
            return None, None
    if vcpus is None:
        return None, None
    legal_mb = vcpus * _VERCEL_MEMORY_PER_VCPU_MB
    if memory_mb != legal_mb:
        logger.warning(
            "Vercel: container_memory %s MB is not legal for %s vCPU(s) — Vercel requires "
            "memory = vcpus * %s MB. Using %s MB; set terminal.container_memory: %s to make it explicit.",
            memory_mb, vcpus, _VERCEL_MEMORY_PER_VCPU_MB, legal_mb, legal_mb)
        memory_mb = legal_mb
    return vcpus, memory_mb


class VercelSandboxEnvironment(BaseEnvironment):
    """Vercel cloud sandbox backend."""

    _stdin_mode = "payload"
    # The askpass prologue checks sudo ``-A`` support inside each command, so no capability probe
    # runs here (a timed-out probe could only be cancelled by stopping the sandbox).
    _sudo_askpass_runtime_checked = True
    # A finished one-shot run must not leave its sandbox running: the env is cached under the SESSION
    # key, so per-turn cleanup_vm(task_id) never found it and the box stayed up (billable) until the
    # idle reaper or the platform's execution_time_limit got it. Read by
    # tools.terminal_tool_lifecycle.release_run_env(); only ever honoured for a NON-persistent env,
    # because a persistent filesystem IS the task's state and is restored from its snapshot.
    _release_when_run_finishes = True

    def __init__(self, runtime: str | None = None, cwd: str = DEFAULT_VERCEL_CWD, timeout: int = 60,
                 cpu: float = 1, memory: int = 5120, disk: int = _DEFAULT_CONTAINER_DISK_MB,
                 persistent_filesystem: bool = True, task_id: str = "default",
                 image: str | None = None, setup_script: str | None = None,
                 setup_timeout: int = DEFAULT_VERCEL_SETUP_TIMEOUT,
                 snapshot_expiration: str | float | timedelta | None = None,
                 execution_time_limit: str | float | timedelta | None = None):
        super().__init__(cwd=cwd, timeout=timeout)
        if disk not in {0, _DEFAULT_CONTAINER_DISK_MB}:
            raise ValueError(
                "Vercel Sandbox does not support configurable container_disk. "
                "Use the default shared setting.")
        self._persistent, self._task_id, self._requested_cwd = persistent_filesystem, task_id, cwd
        # Vercel keeps a snapshot of a stopped sandbox for 30 days unless creation asks for less,
        # and a project has one shared snapshot quota: abandoned ephemeral sandboxes filled it
        # (HTTP 402) on 2026-10-29. A persistent task must still find its own snapshot later, so
        # its lifetime stays the platform default; an ephemeral sandbox gets the configured one.
        # Parsed before any SDK call so a bad value cannot leave a half-built sandbox behind.
        self._snapshot_expiration = (None if self._persistent
                                     else parse_snapshot_expiration(snapshot_expiration))
        self._setup_script = (setup_script or "").strip() or None
        self._setup_timeout = setup_timeout
        self._lock = threading.Lock()
        self._sandbox: SyncSandbox | None = None
        self._client = None
        self._workspace_root = self._remote_home = DEFAULT_VERCEL_CWD
        self._sync_manager: FileSyncManager | None = None
        _ensure_vercel_sdk()
        from vercel.sandbox.sync import SandboxResources
        vcpus, memory_mb = _vercel_resources(cpu, memory)
        # Vercel deprecated runtimes (Aug 2026) and the 0.12 SDK no longer accepts one:
        # a pinned runtime is logged and dropped, and the image is always sent instead.
        if runtime:
            logger.warning("Vercel: terminal.vercel_runtime is deprecated by Vercel and unsupported by "
                           "vercel==0.12.0; ignoring %r and using terminal.vercel_image (default %s)",
                           runtime, DEFAULT_VERCEL_IMAGE)
        self._create_kwargs = {
            # How long the SANDBOX may live, not how long one command may run. Vercel enforces it
            # as a hard cap (a box at its limit is stopped mid-process, not when it goes idle), and
            # the platform default is 5 minutes — so a card doing a clone or a build lost its
            # filesystem mid-turn: _ensure_sandbox_ready() silently recreated it and the agent
            # carried on against an empty box. terminal.vercel_execution_time_limit raises it;
            # without a configured value the old max(terminal.timeout, 5m) stands, so a caller that
            # passes no limit keeps today's behaviour.
            "execution_time_limit": (parse_execution_time_limit(execution_time_limit)
                                     or max(timedelta(seconds=max(self.timeout, 0)),
                                            _MIN_SANDBOX_TIMEOUT)),
            "image": image or DEFAULT_VERCEL_IMAGE,
            # Sent explicitly: the platform default is persistent=True, so a Hermes ephemeral sandbox
            # used to contradict container_persistent: false — every stop (and every hit of the
            # execution_time_limit) then left an automatic ~800 MB snapshot behind, and the project's
            # single snapshot quota filled up. persistent=False means "dies with its session", which
            # is exactly what an ephemeral Hermes filesystem wants; a persistent one is sent as
            # persistent=True so its snapshot survives to be restored.
            "persistent": self._persistent,
            # Attribution for the sweeper: a stopped box that outlives its run is otherwise an
            # anonymous colour-animal name, and "which lane leaks" could only be guessed from
            # timestamps. The profile id is the lane.
            "tags": self._owner_tags(self._task_id),
            "resources": SandboxResources(vcpus=vcpus, memory=memory_mb) if vcpus is not None else None}
        if self._snapshot_expiration is not None:
            self._create_kwargs["snapshot_expiration"] = self._snapshot_expiration
        self._attach_fresh_sandbox(cwd)
        self.init_session()

    def _require_sandbox(self) -> SyncSandbox:
        if self._sandbox is None:
            raise RuntimeError("Vercel sandbox is not attached")
        return self._sandbox

    def _remote_hermes_dir(self) -> str:
        return f"{self._remote_home.rstrip('/')}/.hermes"

    def _vercel_client(self):
        """This environment's SDK client, built once from the profile-scoped credentials."""
        if self._client is None:
            self._client = _make_vercel_client()
        return self._client

    def _create_sandbox(self) -> SyncSandbox:
        _ensure_vercel_sdk()
        from vercel.sandbox.sync import SnapshotSource
        client = self._vercel_client()
        snapshot_id = _load_snapshots().get(self._task_id) if self._persistent and self._task_id else None
        if isinstance(snapshot_id, str) and snapshot_id:
            try:
                source = SnapshotSource(snapshot_id=snapshot_id)
                # A snapshot carries its own filesystem: the image would describe a base the
                # snapshot already replaced, so it is dropped from the restore call.
                restore_kwargs = {k: v for k, v in self._create_kwargs.items() if k != "image"}
                return _retry_vercel_call(
                    "sandbox restore", lambda: client.create_sandbox(**restore_kwargs, source=source),
                    attempts=_CREATE_RETRY_ATTEMPTS)
            except Exception as exc:
                logger.warning("Vercel: failed to restore snapshot %s for task %s; falling back to a fresh sandbox: %s",
                               snapshot_id, self._task_id, exc)
                _delete_snapshot(self._task_id, snapshot_id)
        return _retry_vercel_call("sandbox create", lambda: client.create_sandbox(**self._create_kwargs),
                                  attempts=_CREATE_RETRY_ATTEMPTS)

    def _attach_fresh_sandbox(self, requested_cwd: str) -> None:
        """Create a sandbox, wait until it runs, then wire cwd/home, sync the managed files and
        run the optional setup script before any session is initialised."""
        self._sandbox = self._create_sandbox()
        self._wait_for_running()
        cwd = self._require_sandbox().cwd or ""
        self._workspace_root = cwd if cwd.startswith("/") else DEFAULT_VERCEL_CWD
        self._remote_home = self._detect_remote_home()
        container_base = self._remote_hermes_dir()
        self._sync_manager = FileSyncManager(
            get_files_fn=lambda: iter_sync_files(container_base),
            upload_fn=lambda host_path, remote_path: self._vercel_bulk_upload([(host_path, remote_path)]),
            delete_fn=self._vercel_delete,
            bulk_upload_fn=self._vercel_bulk_upload, bulk_download_fn=self._vercel_bulk_download)
        self.cwd = {"~": self._remote_home, "": self._workspace_root,
                    DEFAULT_VERCEL_CWD: self._workspace_root}.get(requested_cwd, requested_cwd)
        self._sync_manager.sync(force=True)
        self._run_setup_script()

    def _run_setup_script(self) -> None:
        """Upload and run terminal.vercel_setup_script once per fresh sandbox; it must be re-runnable."""
        if not self._setup_script:
            return
        host_path = _resolve_setup_script(self._setup_script)
        try:
            host_path.read_bytes()
        except OSError as exc:
            raise RuntimeError(f"Vercel setup failed: cannot read {host_path}: {exc}") from exc
        self._vercel_bulk_upload([(str(host_path), _SETUP_SCRIPT_REMOTE)])
        try:
            self._run_checked(f"bash {shlex.quote(_SETUP_SCRIPT_REMOTE)}", "setup",
                              tail=_SETUP_OUTPUT_TAIL, timeout=self._setup_timeout)
        except Exception:
            # Construction raises, so cleanup() never runs: stop the half-set-up box here
            # (and destroy it — a stopped box is still an object the sweeper would have to mop).
            self._retire_sandbox(self._sandbox)
            self._sandbox = None
            raise

    def _detect_remote_home(self) -> str:
        try:
            result = self._require_sandbox().run_process(
                "sh", ["-lc", 'printf %s "$HOME"'], cwd=self._workspace_root, capture_output=True)
        except Exception as exc:
            logger.debug("Vercel: home detection failed for task %s: %s", self._task_id, exc)
            return self._workspace_root
        home = _result_parts(result)[0].strip()
        return home if home.startswith("/") else self._workspace_root

    def _wait_for_running(self, timeout: timedelta = _RUNNING_WAIT_TIMEOUT) -> None:
        """Assert the sandbox is running; the 0.12 sync SDK's create/restore call already waits."""
        del timeout  # the SDK blocks inside create_sandbox; there is no poll-until-ready helper
        sandbox, running = self._require_sandbox(), _sandbox_status_type().RUNNING
        status = sandbox.status
        if status is None or status == running:
            return
        if _is_terminal(status):
            raise RuntimeError(f"Sandbox entered terminal state: {status}")
        raise RuntimeError(f"Sandbox did not reach running state (last status: {status})")

    @staticmethod
    def _stop_sandbox(sandbox: SyncSandbox | None) -> None:
        if sandbox is None:
            return
        with contextlib.suppress(Exception):
            sandbox.stop()

    @staticmethod
    def _owner_tags(task_id: str) -> dict[str, str]:
        """Tags sent at creation: which lane owns the box, which card, and the session run handle.

        The host sweeper keys on these (``profiles/mumu/scripts/vercel_sandbox_sweeper.py``):
        ``hermes_profile`` names the owning lane, ``hermes_task`` the kanban card, and
        ``hermes_session`` the board session whose run row decides whether the box still has a
        driver. A box orphaned by a crashed or killed turn cannot be told from a working one by
        its age, so the sweeper needs an owner handle: the board records the session id on the
        run's ``owner_admitted`` event, so ``task_runs.status`` + ``last_heartbeat_at`` +
        ``tasks.claim_expires`` decide liveness without guessing.

        ``hermes_session`` is the FULL session id (70 chars: ``local-`` + 64 hex). Vercel accepts
        tag values up to 256 characters (measured live 2026-12-20: 70- and 80-char values
        round-trip intact through create and ``PATCH /v2/sandboxes/{name}``; a 500-char value is
        refused with HTTP 400 "should NOT be longer than 256 characters"). A value longer than
        that is NEVER silently cut: it becomes the deterministic derived key
        ``h`` + sha256(value)[:32], which the sweeper computes the same way. Values are
        sanitised to ``[A-Za-z0-9-_.:]`` because Vercel rejects an illegal tag value and that
        would fail the create, turning attribution into an outage. The card id is
        ``HERMES_KANBAN_TASK``, not ``task_id``: the terminal env is cached under a resolved key
        (``session:<route>``, ``default``), which is not the card the box works for.
        """
        profile = profile_name_for_home(get_hermes_home()) or ""
        session = (os.environ.get("HERMES_SESSION_ID") or "").strip()
        card = (os.environ.get("HERMES_KANBAN_TASK") or "").strip() or str(task_id or "").strip()
        if card == "default":
            card = ""
        tags = {"hermes": "sandbox"}
        for key, value in (("hermes_profile", profile), ("hermes_task", card), ("hermes_session", session)):
            value = "".join(
                ch for ch in value if (ch.isascii() and ch.isalnum()) or ch in "-_.:"
            ).strip("-_.:")
            if not value:
                continue
            if len(value) > _TAG_VALUE_MAX_LEN:
                value = "h" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]
            tags[key] = value
        return tags

    def _retire_sandbox(self, sandbox: SyncSandbox | None, *, adopt_snapshot: bool = False) -> None:
        """End a sandbox's life: stop it and destroy the object unless it IS a restore point.

        ``stop()`` is not an end. Vercel keeps a stopped sandbox in the project's list until
        something destroys it — the object has no TTL (only its snapshot expires) — so stopping
        the box at teardown and walking away leaves one object per run behind. Measured
        2026-11-06: the nightly sweeper was destroying 236 → 269 → 299 of them and nothing else
        ever did; the mop was the only reclamation path.

        The one box worth keeping is a persistent task's, whose stop snapshot is what the next
        create restores from (``destroy()`` keeps snapshots, but read the id before removing the
        object). Everything else — an ephemeral env, a failed setup, a killed command — is
        destroyed here.
        """
        self._stop_sandbox(sandbox)
        if sandbox is None:
            return
        if adopt_snapshot:
            self._adopt_stop_snapshot(sandbox)
        if self._persistent and adopt_snapshot:
            return
        try:
            sandbox.destroy()
        except Exception as exc:
            # A failed destroy is a billable leftover, not a failed teardown: the nightly sweep
            # still reclaims it, so warn with the name rather than raising out of cleanup().
            logger.warning("Vercel: could not destroy sandbox %s for task %s; it stays stopped "
                           "until the sweeper reclaims it: %s", sandbox.name, self._task_id, exc)

    def _adopt_stop_snapshot(self, sandbox: SyncSandbox) -> None:
        """Store the snapshot Vercel took when *sandbox* stopped, as this task's restore point.

        A persistent sandbox gets an automatic snapshot on stop (the stop response carries it as
        ``snapshot.creationMethod: "automatic"``, ~800 MB). Hermes used to take its own snapshot
        BEFORE stopping, so every persistent teardown left two: the platform's plus the one keyed
        in ``vercel_sandbox_snapshots.json``, against a single project-wide quota. The platform's
        is now authoritative — it is the same filesystem, it costs one object instead of two, and
        it exists even if this process dies instead of reaching cleanup(). So: read the id back
        after the stop and key the task to it.
        """
        if not self._persistent or not self._task_id:
            return
        # Read the stopped sandbox back: the handle's own current_snapshot_id can still point at
        # the snapshot a RESTORED sandbox was created from, which would key the task to its old
        # (soon to be swept) snapshot. The live read after the stop reports the new one.
        try:
            stopped = self._vercel_client().get_sandbox(name=sandbox.name)
        except Exception as exc:
            logger.warning("Vercel: could not read back the stop snapshot for task %s (%s); it "
                           "keeps its previous snapshot", self._task_id, exc)
            return
        snapshot_id = _extract_snapshot_id(stopped.current_snapshot_id)
        if not snapshot_id:
            logger.warning("Vercel: task %s stopped without a snapshot id; its next sandbox "
                           "starts from scratch", self._task_id)
            return
        previous = _load_snapshots().get(self._task_id)
        # snapshot() already stopped the sandbox: a failed metadata write must not escape cleanup
        # (it would skip the stop below and leave the closed env's processes unsettled).
        try:
            _store_snapshot(self._task_id, snapshot_id)
        except Exception as exc:
            logger.warning("Vercel: saving snapshot %s for task %s failed: %s", snapshot_id, self._task_id, exc,
                           exc_info=True)
            return
        logger.info("Vercel: saved filesystem snapshot %s for task %s", snapshot_id, self._task_id)
        # One snapshot per task, or a long-lived task fills the project's single snapshot quota
        # (~800 MB per turn, 30-day expiry). Vercel's own retention policy cannot do this: it
        # counts per sandbox NAME and Hermes names every sandbox freshly, so nothing is ever
        # evicted (measured live: a snapshot survived its child's creation with count=1).
        if previous and previous != snapshot_id:
            self._delete_superseded_snapshot(previous)

    def _delete_superseded_snapshot(self, snapshot_id: str) -> None:
        """Delete a task's previous snapshot; a failure is a warning, never a failed teardown."""
        try:
            # The 0.10 sync SDK deletes through the snapshot handle, not the client.
            self._vercel_client().get_snapshot(snapshot_id=snapshot_id).delete()
        except Exception as exc:
            logger.warning("Vercel: could not delete superseded snapshot %s (it expires on its "
                           "own): %s", snapshot_id, exc)
            return
        logger.info("Vercel: deleted superseded snapshot %s", snapshot_id)

    def _ensure_sandbox_ready(self) -> None:
        """Reuse a healthy sandbox; recreate when the refresh fails or it hit a terminal state."""
        sandbox = self._sandbox
        requested_cwd = self.cwd or self._requested_cwd or DEFAULT_VERCEL_CWD
        if sandbox is not None:
            try:
                # 0.12 has no handle.refresh(); re-fetching by name is the equivalent read.
                self._sandbox = sandbox = self._vercel_client().get_sandbox(name=sandbox.name)
            except Exception as exc:
                logger.warning("Vercel: sandbox refresh failed for task %s: %s; recreating", self._task_id, exc)
            else:
                status = sandbox.status
                if not _is_terminal(status):
                    self._wait_for_running()
                    return
                logger.warning("Vercel: sandbox %s entered state %s for task %s; creating a fresh one "
                               "(anything outside $HOME/.hermes is gone — raise "
                               "terminal.vercel_execution_time_limit if a turn needs longer)",
                               sandbox.name, status, self._task_id)
            self._mark_recreated()
        self._attach_fresh_sandbox(requested_cwd)

    def _run_checked(self, script: str, label: str, *, tail: int | None = None,
                     timeout: int | None = None) -> None:
        """Run *script* under ``bash -lc``; ``timeout`` maps to the SDK's ``kill_after`` seconds."""
        kwargs = {"cwd": self._workspace_root, "capture_output": True}
        if timeout is not None:
            kwargs["kill_after"] = timeout
        output, returncode = _result_parts(
            self._require_sandbox().run_process("bash", ["-lc", script], **kwargs))
        if returncode != 0:
            raise RuntimeError(f"Vercel {label} failed: {_tail_cap(output.strip(), tail)}")

    def _vercel_bulk_upload(self, files: list[tuple[str, str]]) -> None:
        if not files:
            return
        payload = [(remote_path, Path(host_path).read_bytes()) for host_path, remote_path in files]
        sandbox = self._require_sandbox()

        def upload() -> None:
            with sandbox.fs.batch() as batch:
                for remote_path, content in payload:
                    batch.write_bytes(remote_path, content)

        _retry_vercel_call("write_files", upload, attempts=3)

    def _vercel_delete(self, remote_paths: list[str]) -> None:
        if remote_paths:
            self._run_checked(quoted_rm_command(remote_paths), "delete")

    def _vercel_bulk_download(self, dest_tar_path: Path) -> None:
        archive_member = self._remote_hermes_dir().lstrip("/")
        remote_tar = f"/tmp/.hermes_sync.{os.getpid()}.tar"  # no-tmp: ok — remote sandbox path
        sandbox = self._require_sandbox()
        try:
            # --exclude: live sockets cannot be archived ("socket ignored") and must not fail the download.
            self._run_checked(f"tar cf {shlex.quote(remote_tar)} --exclude='*.sock' -C / {shlex.quote(archive_member)}",
                              "bulk download")
            # 0.12 exposes no download_file(); the archive is read back through the filesystem handle.
            dest_tar_path.write_bytes(sandbox.fs.read_bytes(remote_tar))
        finally:
            with contextlib.suppress(Exception):
                sandbox.run_process("bash", ["-lc", f"rm -f {shlex.quote(remote_tar)}"],
                                    cwd=self._workspace_root, capture_output=True)

    def _before_execute(self) -> None:
        with self._lock:
            self._ensure_sandbox_ready()
            if self._sync_manager is not None:
                self._sync_manager.sync()

    def _run_bash(self, cmd_string: str, *, login: bool = False, timeout: int = 120, stdin_data: str | None = None):
        """``timeout`` is enforced by the base ``_wait_for_process`` via ``cancel_fn`` (the SDK has no
        per-exec timeout). Payload stdin is staged through the SDK so it never becomes a shell argv."""
        del timeout
        sandbox, workspace_root, lock = self._require_sandbox(), self._workspace_root, self._lock

        # Guarded by ``lock`` so cancel() and dispatch agree on whether the shell
        # has taken ownership of (opened + unlinked) the staged stdin file.
        state = {"cancelled": False, "staged": None, "dispatched": False}

        def scrub_staged() -> None:  # caller holds ``lock``
            if state["staged"] and not state["dispatched"]:
                # Staged but never dispatched: scrub the payload (may hold a
                # sudo password). Once dispatched the user shell unlinks it
                # itself, so kill() sends no extra command.
                with contextlib.suppress(Exception):
                    sandbox.fs.write_bytes(state["staged"], b"", mode=0o600)
                state["staged"] = None

        def cancel() -> None:
            with lock:
                state["cancelled"] = True
                scrub_staged()
                # A killed command leaves the box unusable; retire it rather than stopping it
                # into the project's stopped-sandbox backlog.
                self._retire_sandbox(sandbox)

        def exec_fn() -> tuple[str, int]:
            command = cmd_string
            if stdin_data:  # empty stdin == no stdin, as on base (heredoc skipped it)
                with lock:
                    if state["cancelled"]:
                        return ("", 130)
                remote_stdin = self._staged_stdin_path()
                stdin_payload = stdin_data.encode("utf-8", "surrogateescape")
                _retry_vercel_call(
                    "stdin upload",
                    lambda: sandbox.fs.write_bytes(remote_stdin, stdin_payload, mode=0o600),
                    attempts=_WRITE_RETRY_ATTEMPTS,
                )
                command = self._redirect_stdin_from_file(cmd_string, remote_stdin)
                with lock:
                    state["staged"] = remote_stdin
            with lock:
                if state["cancelled"]:
                    # cancel() may have run mid-upload, before ``staged`` was set.
                    scrub_staged()
                    return ("", 130)
                state["dispatched"] = True
            return _result_parts(sandbox.run_process(
                "bash", ["-lc" if login else "-c", command], cwd=workspace_root, capture_output=True))
        return _ThreadedProcessHandle(exec_fn, cancel_fn=cancel)

    def cleanup(self):
        with self._lock:
            sandbox, sync_manager = self._sandbox, self._sync_manager
            if sandbox is not None and sync_manager is not None:
                try:
                    sync_manager.sync_back()
                except Exception as exc:
                    logger.warning("Vercel: sync_back failed for task %s: %s", self._task_id, exc)
            self._sandbox = None
            self._sync_manager = None
        if sandbox is None:
            return
        # Stop FIRST on a persistent env: the stop is what asks Vercel for the snapshot, so the
        # id to remember does not exist until then (see _adopt_stop_snapshot). Then destroy the
        # object itself — a stopped sandbox is a live object with no TTL, not a reclaimed one.
        self._retire_sandbox(sandbox, adopt_snapshot=True)
        client, self._client = self._client, None
        if client is not None:
            with contextlib.suppress(Exception):
                client.close()
