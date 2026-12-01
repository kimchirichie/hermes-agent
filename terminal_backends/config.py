"""Terminal backend configuration: scope-aware TERMINAL_* reads, env-var parsing,
container-cwd sanity checks, plugin-backend classification, and the ``_quiet``
best-effort block shared by the terminal_tool_* modules.

Split out of ``tools/terminal_tool.py``; every public/patched name is re-imported there,
so ``tools.terminal_tool.<name>`` keeps resolving (and monkeypatching) as before.
"""

import functools
import logging
import json
import os
import posixpath
import re
from contextlib import contextmanager
from datetime import timedelta
from typing import Any, overload

# Log-record parity with the origin module.
logger = logging.getLogger("tools.terminal_tool")


@contextmanager
def _quiet(label: str, *args, exc=Exception, level: int = logging.DEBUG):
    """Best-effort block: swallow *exc*, log *label* (``%``-formatted with *args*)
    at *level* with the traceback. For janitor/advisory work that must never
    take the terminal tool down."""
    try:
        yield
    except exc:
        logger.log(level, label, *args, exc_info=True)


def _parse_env_var(name: str, default: str, converter: Any = int, type_label: str = "integer"):
    """Parse an env var with *converter*, raising a clear ValueError on bad
    values (e.g. TERMINAL_TIMEOUT=5m) instead of an opaque crash. TERMINAL_*
    names are read scope-aware via :func:`_tenv`."""
    raw = _tenv(name, default) if name.startswith("TERMINAL_") else os.getenv(name, default)
    try:
        return converter(raw)
    except (ValueError, json.JSONDecodeError):
        raise ValueError(
            f"Invalid value for {name}: {raw!r} (expected {type_label}). "
            f"Check ~/.hermes/.env or environment variables."
        )


# (current home, Hermes root) -> profile name; only homes that exist are stored (see home_profile_name).
_HOME_PROFILE_NAMES: dict[tuple[str, str], str] = {}


def home_profile_name() -> str:
    """Profile name of the current Hermes home (the process home, or a routed turn's bound home);
    ``"default"`` when it cannot be resolved. One lookup for every reader that must agree: the
    persistent-Docker container key, the container's profile label, the name the TUI stamps on its
    sessions (``get_active_profile_name``, so ``custom`` for a home inside the root that is not a
    ``profiles/<name>`` home), and the file panel's sandbox names.

    Memoized per (home, root) path pair: the lookup resolves three paths and runs on every
    container-key resolution, several times per tool call."""
    try:
        from hermes_cli.profiles import get_active_profile_name
        from hermes_constants import get_default_hermes_root, get_hermes_home

        home = get_hermes_home()
        key = (str(home), str(get_default_hermes_root()))
        if (cached := _HOME_PROFILE_NAMES.get(key)) is not None:
            return cached
        name = get_active_profile_name() or "default"
        if home.exists():  # a home created later may resolve differently
            _HOME_PROFILE_NAMES[key] = name
        return name
    except (ImportError, OSError, RuntimeError, ValueError):  # an unresolvable home keeps the shared default key
        return "default"


def profile_container_key(profile: str) -> str:
    """Persistent-Docker container key of a profile: the default profile stays literally ``"default"``."""
    return "default" if profile == "default" else f"profile:{profile}"


# Vercel accepts a snapshot lifetime of 0 (never expire) or 1 day to 10 years; anything in
# between is rejected by the API, so it is rejected here instead — at config load, not when a
# sandbox is created.
SNAPSHOT_EXPIRATION_MIN = timedelta(days=1)
SNAPSHOT_EXPIRATION_MAX = timedelta(days=3650)  # ten years
_DURATION_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800, "y": 31536000}
_DURATION_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([smhdwy])$", re.IGNORECASE)

# A sandbox's own lifetime (Vercel's ``execution_time_limit``) is not the same kind of knob as a
# snapshot's: it is the wall clock the box is allowed to exist, and Vercel enforces it as a HARD
# cap — a sandbox at its limit is stopped mid-process, not when it goes idle. A day is well past
# any real turn and keeps a leaked box from living forever; a minute is the shortest useful value.
EXECUTION_TIME_LIMIT_MIN = timedelta(minutes=1)
EXECUTION_TIME_LIMIT_MAX = timedelta(hours=24)


def _parse_duration(value: str | float | timedelta | None, label: str) -> timedelta | None:
    """timedelta from a ``timedelta``, a number of seconds, or a ``<number><unit>`` string.

    ``None``/``""`` means "unset" and returns ``None``; a bare ``0`` returns ``timedelta(0)``.
    Range checks belong to the caller: the two Vercel durations accept different windows.
    """
    if value is None:
        return None
    if isinstance(value, timedelta):
        return value
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a duration, got {value!r}")
    if isinstance(value, (int, float)):
        return timedelta(seconds=value)
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a duration string, got {type(value).__name__}")
    raw = value.strip().lower()
    if not raw:
        return None
    match = _DURATION_RE.match(raw)
    if not match:
        if re.fullmatch(r"0+(?:\.0+)?", raw):
            return timedelta(0)  # bare "0": the API's own zero case
        raise ValueError(
            f"{label} {value!r} is not a duration; use a number and a unit, "
            "e.g. 45m, 2h, 1d (s, m, h, d, w, y)")
    return timedelta(seconds=float(match.group(1)) * _DURATION_UNITS[match.group(2)])


def parse_snapshot_expiration(value: str | float | timedelta | None) -> timedelta | None:
    """Snapshot lifetime from a ``terminal.vercel_snapshot_expiration`` value.

    Accepts a ``timedelta``, a number of seconds, or a ``<number><unit>`` string (s m h d w y).
    ``None``/``""`` means "let Vercel decide" (30 days). Zero means never expire, the Sandbox
    API's own convention. A nonzero value outside 1 day .. 10 years raises ValueError: the API
    would reject it anyway, and failing here keeps the error at config load with a fix hint.
    """
    delta = _parse_duration(value, "snapshot expiration")
    if delta and not SNAPSHOT_EXPIRATION_MIN <= delta <= SNAPSHOT_EXPIRATION_MAX:
        raise ValueError(
            f"snapshot expiration {value!r} is out of range: use 0 (never expire) or between "
            "1 day and 10 years (the Vercel Sandbox API's own limits)")
    return delta


def parse_execution_time_limit(value: str | float | timedelta | None) -> timedelta | None:
    """Sandbox lifetime from a ``terminal.vercel_execution_time_limit`` value.

    This is how long the cloud sandbox itself may live, not how long one command may run: Vercel
    stops the box when the limit is reached, even mid-process, and Hermes then transparently
    starts a new one — losing everything outside ``$HOME/.hermes`` (a cloned repo, a build tree).
    The platform's own default is 5 minutes, which truncated real card turns, so Hermes sends a
    longer one (``45m`` by default, the Hobby plan's session ceiling).

    ``None``/``""`` means "send nothing and keep the platform default". A value must fall in
    1 minute .. 24 hours; outside that it is a config typo, and failing at config load beats
    failing on a create call.
    """
    delta = _parse_duration(value, "execution time limit")
    if delta is None:
        return None
    if not EXECUTION_TIME_LIMIT_MIN <= delta <= EXECUTION_TIME_LIMIT_MAX:
        raise ValueError(
            f"execution time limit {value!r} is out of range: use 1 minute to 24 hours, "
            "e.g. 45m or 2h")
    return delta


def _safe_getcwd() -> str:
    """``os.getcwd()`` tolerant of a deleted cwd (FileNotFoundError) or a macOS
    TCC-protected one without Full Disk Access (PermissionError); falls back
    to TERMINAL_CWD, then the home directory."""
    try:
        return os.getcwd()
    except (FileNotFoundError, PermissionError):
        return _tenv("TERMINAL_CWD") or os.path.expanduser("~")


# Host-cwd shapes that cannot exist inside a container sandbox: POSIX user dirs and ANY Windows
# drive path (``D:\\...``, ``e:/...``) as they leak toward a Linux ``-w`` flag.
_HOST_CWD_PREFIXES = ("/Users/", "/home/")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")


def _is_host_cwd(path: str) -> bool:
    return path.startswith(_HOST_CWD_PREFIXES) or bool(_WINDOWS_DRIVE_RE.match(path))


def _is_windows_drive_path(path: str) -> bool:
    """True for any ``D:\\...`` / ``e:/...`` path. Not a username check."""
    return bool(path) and bool(_WINDOWS_DRIVE_RE.match(path))


def _host_path_key(path: str) -> str:
    """Compare host paths without caring about slash style or drive-letter case.

    A trailing slash is not significant, except we never collapse a drive root
    (``C:/``) into a bare ``C:`` that would prefix-match every path on that drive.
    """
    text = (path or "").replace("\\", "/")
    if len(text) >= 2 and text[1] == ":":
        text = text[0].lower() + text[1:]
    if len(text) > 3:
        text = text.rstrip("/")
    return text


def translate_mounted_host_path(path: str, host_root: str, container_root: str) -> str | None:
    """Map *path* onto *container_root* when it is *host_root* or a child of it.

    Returns None when *path* is not under that host directory. Slash style and
    drive-letter case do not matter; a sibling directory (``proj`` vs ``proj-other``)
    is not a child.
    """
    if not isinstance(path, str) or not isinstance(host_root, str) or not isinstance(container_root, str):
        return None
    if not path or not host_root or not container_root:
        return None
    key = _host_path_key(path)
    root = _host_path_key(host_root)
    if not key or not root:
        return None
    mount = container_root.rstrip("/") or "/"
    if key == root:
        return mount
    prefix = root if root.endswith("/") else root + "/"
    if not key.startswith(prefix):
        return None
    return f"{mount}/{key[len(prefix):]}"


def cwd_follows_host_mount(cwd: str, mount: str) -> bool:
    """True when *cwd* was the host workspace (or the assumed ``/workspace`` view of it).

    An explicit in-container path other than that assumption is left alone.
    """
    if not mount or not cwd or cwd == mount:
        return False
    if _is_unusable_container_cwd(cwd):
        return True
    return cwd == "/workspace" and mount != "/workspace"

_CONTAINER_BACKENDS = frozenset({"docker", "modal", "daytona", "vercel_sandbox"})
_BUILTIN_BACKENDS = _CONTAINER_BACKENDS | {"local", "ssh", "managed_modal"}


def _plugin_registry_lookup(env_type: str, fn_name: str, default, *args):
    """Call ``agent.terminal_env_registry.<fn_name>(env_type, *args)`` for a
    plugin backend. Fail-soft: *default* for built-in/empty backends, when the
    registry is unavailable, or when the provider raises — a misbehaving plugin
    must never take the terminal tool down."""
    if not env_type or env_type in _BUILTIN_BACKENDS:
        return default
    try:
        import agent.terminal_env_registry as reg

        return getattr(reg, fn_name)(env_type, *args)
    except Exception:
        return default


def _plugin_env_flag(env_type: str, attr: str, default=False):
    """Classification flag of a plugin-registered backend (fail-soft, see above)."""
    return _plugin_registry_lookup(env_type, "provider_flag", default, attr, default)


def _is_container_backend(env_type: str) -> bool:
    """True for built-in container backends and plugins declaring ``is_container``."""
    return env_type in _CONTAINER_BACKENDS or _plugin_env_flag(env_type, "is_container")


def _get_plugin_env_provider(env_type: str):
    """Return the registered plugin provider for *env_type*, or None."""
    return _plugin_registry_lookup(env_type, "get_provider", None)


def plugin_sandbox_home(env: Any) -> str | None:
    """The home a plugin environment started in (``_build_plugin_env`` stamps it per environment, so two
    sandboxes of one backend never share it), or None."""
    home = getattr(env, "_hermes_sandbox_home", None)
    return home if isinstance(home, str) and posixpath.isabs(home) and home != "/" else None


def _in_sandbox_home(cwd: Any, env: Any) -> bool:
    """True for *cwd* at or under *env*'s sandbox home: a ``cd`` inside that sandbox, not a host workspace,
    even when it looks like one (``/home/...``)."""
    home = plugin_sandbox_home(env)
    if not home or not isinstance(cwd, str) or not posixpath.isabs(cwd):
        return False
    home, cwd = posixpath.normpath(home), posixpath.normpath(cwd)
    return cwd == home or cwd.startswith(home + "/")


@functools.lru_cache(maxsize=32)
def _launch_dirs(home: str, native_home: str) -> frozenset[str]:
    """The lexical launch set for one Hermes home. The root depends on that home and the platform default home
    (``native_home``, which keys the cache too); the install root is fixed per process. Cached: the shared root
    memo holds a single entry and thrashed when called once per command."""
    from hermes_cli._startup_fast import project_root_str
    from hermes_constants import get_default_hermes_root

    root = posixpath.normpath(str(get_default_hermes_root(home=home)))
    return frozenset({home, root, posixpath.join(home, "home"), posixpath.join(root, "home"), project_root_str()})


def _is_container_launch_dir(path: str) -> bool:
    """True when *path* (absolute) IS a directory Hermes starts in inside a container: the Hermes home, the
    Hermes root (``/opt/data`` in the official image, which is also the image user's HOME), ``home/`` under
    each, or the install root (``/opt/hermes``, as its real path). Those exist only in the container, never on
    an SSH target. The candidate is compared lexically: a symlink on this machine says nothing about the target.
    On a host they are left alone, since an SSH target may share the layout (``~/.hermes`` on an NFS home)."""
    from hermes_constants import _get_platform_default_hermes_home, get_hermes_home, is_container

    if not is_container():
        return False
    home = posixpath.normpath(str(get_hermes_home()))
    return posixpath.normpath(path) in _launch_dirs(home, str(_get_platform_default_hermes_home()))


@overload
def coerce_ssh_remote_cwd(cwd: str, env_type: str | None) -> str: ...
@overload
def coerce_ssh_remote_cwd(cwd: None, env_type: str | None) -> None: ...
def coerce_ssh_remote_cwd(cwd: str | None, env_type: str | None) -> str | None:
    """Cwd to send to an SSH backend.

    ``~``-prefixed paths stay literal so the remote shell expands them to the
    SSH user's home. The Hermes process's subprocess home (``/opt/data/home``
    in the official Docker image) is a directory on the machine running
    Hermes: it and anything under it are rewritten onto the remote ``~``, since
    ``cd`` into the host path exits 126 on the target. In a container, the
    directories Hermes starts in (the Hermes home, its root ``/opt/data``,
    which is also the image user's HOME, ``home/`` under each, the install
    root) map to ``~`` too; folders below them are kept, except under the
    subprocess home (above), since a remote may use the same path. A
    subprocess home that is the OS user's real home is left alone: a remote
    path may legitimately match it. Other backends are unchanged.
    """
    if not isinstance(cwd, str) or (env_type or "").strip().lower() != "ssh":
        return cwd
    text = cwd.strip()
    if not text or text.startswith("~"):
        return text or "~"
    if not posixpath.isabs(text):
        return text
    if _is_container_launch_dir(text):
        return "~"
    from hermes_constants import get_real_home, get_subprocess_home

    home = get_subprocess_home()
    if not home or posixpath.normpath(home) == posixpath.normpath(get_real_home()):
        return text
    rel = posixpath.relpath(posixpath.normpath(text), posixpath.normpath(home))
    if rel == ".":
        return "~"
    return text if rel == ".." or rel.startswith("../") else f"~/{rel}"


def _is_mounted_host_cwd(cwd: str, mounted_host: str | None) -> bool:
    """True when *cwd* is the host directory mounted at ``/workspace``.

    Checked before the ``/Users`` / ``/home`` / drive-letter heuristic: a WSL
    checkout under ``/mnt/...`` or an absolute path under ``/srv/...`` is
    ``os.path.isabs`` and would otherwise look like a valid container workdir.
    """
    if not cwd or not isinstance(mounted_host, str) or not mounted_host:
        return False
    try:
        left = os.path.normpath(os.path.abspath(os.path.expanduser(cwd)))
        right = os.path.normpath(os.path.abspath(os.path.expanduser(mounted_host)))
    except (OSError, ValueError):
        return False
    return left == right


def _is_unusable_container_cwd(cwd: str, *, mounted_host: str | None = None) -> bool:
    """True if *cwd* is a host or relative path that can't be a container
    workdir: ``docker run -w`` needs an absolute in-sandbox path, otherwise the
    container fails to start (exit 125). Windows drive paths aren't ``isabs``
    on POSIX, so they're caught by the prefix check.

    The directory mounted at ``/workspace`` is unusable inside the container
    even when it matches none of those prefixes. That equality check runs
    first so ``/mnt/...`` and ``/srv/...`` are not wrapped as ``cd`` targets.
    """
    if not cwd:
        return False
    if _is_mounted_host_cwd(cwd, mounted_host):
        return True
    return _is_host_cwd(cwd) or not os.path.isabs(cwd)


def _tenv(name: str, default: str = "") -> str:
    """Scope-aware read of a ``TERMINAL_*`` variable. Every terminal setting
    must go through this: under gateway multiplexing the active profile's
    config arrives via a per-turn scope, and a raw ``os.getenv`` would read
    whatever a previous turn pinned into the process env (cross-profile leak)."""
    from terminal_backends.terminal_scope import terminal_env

    return terminal_env(name, default)


def _tenv_bool(name: str, default: str) -> bool:
    """Scope-aware boolean ``TERMINAL_*`` read: true/1/yes (case-insensitive)."""
    return _tenv(name, default).lower() in {"true", "1", "yes"}
