"""The ``terminal.sandbox_lifecycle`` defaults: provider selection and per-backend settings.

Split out of ``hermes_cli/config_defaults.py`` (its FILE_LINES cap). Pure data; ``DEFAULT_CONFIG``
splats this block into its ``terminal`` section, so the keys and their values are unchanged and
``scripts/ci/check_docs_drift.py`` sees the same leaves.
"""


def sandbox_lifecycle_defaults() -> dict:
    """The ``sandbox_lifecycle`` key of ``DEFAULT_CONFIG["terminal"]``."""
    return {
        # Sandbox LIFECYCLE plane (terminal_backends/sandbox_lifecycle.py): which backend owns the
        # host reaper/watch's inventory and reclamation calls, plus that backend's own settings
        # under its own key. Callers never name a backend, so swapping providers is config-only.
        # "vercel" is the only implementation today; "docker" is the shape for a local
        # ephemeral-container host (no implementation in this tree yet).
        "sandbox_lifecycle": {
            "provider": "vercel",
            "vercel": {
                "api_base": "https://api.vercel.com",
                "timeout_seconds": 60,
                # Total attempts, not extra retries: 1 means one try with no retry.
                "retries": 3,
            },
            "docker": {
                "host": "unix:///var/run/docker.sock",
                "label_prefix": "hermes-sandbox",
                "prune_stopped_after_seconds": 7200,
            },
        },
    }
