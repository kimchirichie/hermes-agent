"""The ``agent.restart_*`` defaults: phased and ordered graceful-restart budgets.

Split out of ``hermes_cli/config_defaults.py`` (its FILE_LINES cap). Pure data; ``DEFAULT_CONFIG``
splats this block into its ``agent`` section, so the keys and their values are unchanged and
``scripts/ci/check_docs_drift.py`` sees the same leaves.
"""


def restart_defaults() -> dict:
    """The graceful-restart keys of ``DEFAULT_CONFIG["agent"]``."""
    return {
        # In-band restart (/restart, SIGUSR1, `hermes update`) is "restart when idle": the gateway
        # keeps serving (new turns, notices, delegation completions) and restarts at the first moment
        # no work is in flight. Live work is never interrupted on a timer: each time this many seconds
        # pass with work still running, a WARNING names every unit and the wait continues. Only a
        # forced restart (`pause-for-update` with force) or SIGTERM stops live work.
        "restart_after_turn_timeout": 1800,
        # Phased graceful restart (default off: the restart waits as before). On: the kanban board
        # stops first (no spawns, workers pause after the model request in flight), chat sessions
        # wind down after, and ONE monotonic deadline ``restart_hard_deadline`` from the request is
        # the absolute maximum: the stop starts ``restart_stop_reserve`` seconds early so the
        # gateway is gone by then. ``restart_board_budget`` and ``restart_sessions_budget`` are
        # sub-budgets of the same deadline, never additions to it.
        "restart_phased": False,
        "restart_hard_deadline": 600,
        "restart_stop_reserve": 45,
        "restart_board_budget": 360,
        "restart_sessions_budget": 90,
        # Ordered graceful restart (default off: the phased path above runs unchanged). On, the
        # board phase is bounded end to end: the ONE provider request in flight is cut at
        # ``restart_request_completion_cap`` seconds from its own start (never through
        # agent.stream_max_lifetime, whose floor makes a small cap 180s remote / 900s local), a
        # retry boundary pauses instead of opening another attempt, the sessions sub-budget is
        # enforced, and a published phase is honoured only while its wall-clock deadline is live.
        # Env HERMES_RESTART_ORDERED. Implies ``restart_phased``.
        "restart_ordered": False,
        # Seconds one in-flight provider request may take after an ordered restart is requested,
        # counted from the call's own start and clamped by the restart's hard deadline.
        "restart_request_completion_cap": 120,
        # Seconds a durable ``state/voice_last_session.json`` record may be old and still produce
        # a local-voice resume intent after an ordered restart (used by the resume step).
        "restart_voice_intent_max_age": 43200,
    }
