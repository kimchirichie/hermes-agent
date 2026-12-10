"""Phased graceful restart: board first, chat sessions last, one hard deadline.

Behind ``agent.restart_phased`` (default off: ``load_phase_settings`` returns None and nothing in
``restart_when_idle`` changes). On, a restart request anchors ONE monotonic deadline D
(``agent.restart_hard_deadline``, default 600 s) the first time the wait starts; a second request
never moves it. Phases are sub-budgets of D, never additions to it:

    board     kanban stops spawning (the dispatcher already gates on ``_restart_requested``); each
              worker pauses after the model request in flight (``agent/kanban_restart_pause.py``)
    sessions  chat turns soft-stop at their next step boundary (``agent/restart_soft_stop.py``)
    force     at D - reserve the stop starts with zeroed budgets: cron, delegations and any turn
              are cut, so the process is gone by D

The phase is published in gateway_state.json (``restart_phase``) next to ``restart_requested``.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any, Optional

logger = logging.getLogger("gateway.run")

BOARD, SESSIONS, FORCE = "board", "sessions", "force"
_MARGIN_S = 10.0
# Ordered-only: the longest gap between two published phase writes. The wait polls at 0.1 s; a
# write per poll would be 10 I/O ops a second for the whole restart, so throttle to ~1/s (§5).
_REPUBLISH_EVERY_S = 1.0
_FALSE = frozenset({"0", "false", "no", "off", "disable", "disabled", ""})


@dataclass(frozen=True)
class PhaseSettings:
    deadline_s: float
    reserve_s: float
    board_s: float
    sessions_s: float
    ordered: bool = False
    request_completion_cap_s: float = 120.0

    @property
    def force_at_s(self) -> float:
        return max(0.0, self.deadline_s - self.reserve_s)


def clamp_settings(deadline: float, reserve: float, board: float, sessions: float,
                   *, ordered: bool = False, request_completion_cap: float = 120.0) -> PhaseSettings:
    """Sub-budgets fit inside the deadline: board + sessions <= deadline - reserve - margin."""
    deadline = max(1.0, float(deadline))
    reserve = min(max(0.0, float(reserve)), deadline)
    room = max(0.0, deadline - reserve - _MARGIN_S)
    board = min(max(0.0, float(board)), room)
    sessions = min(max(0.0, float(sessions)), room - board)
    cap = max(1.0, float(request_completion_cap))
    return PhaseSettings(deadline, reserve, board, sessions, bool(ordered), cap)


def _num(raw: Any, default: float) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if value == value and value >= 0 else default


def _truthy(raw: Any) -> bool:
    return str(raw).strip().lower() not in _FALSE


def load_phase_settings() -> Optional[PhaseSettings]:
    """None when BOTH feature flags are off (the code default).

    ``agent.restart_ordered`` implies the phased machinery: settings are returned when either flag
    is on, and ``settings.ordered`` says which mode the publisher and every agent-side checkpoint
    must use. Flag off on both = today's code path byte-for-byte.
    """
    from hermes_cli.config import cfg_get
    from gateway.run import _load_gateway_config
    cfg = _load_gateway_config()

    def agent_key(key: str, env: str, default: Any) -> Any:
        raw = os.getenv(env)
        return raw if raw is not None and raw.strip() else cfg_get(cfg, "agent", key, default=default)

    phased = _truthy(agent_key("restart_phased", "HERMES_RESTART_PHASED", False))
    ordered = _truthy(agent_key("restart_ordered", "HERMES_RESTART_ORDERED", False))
    if not phased and not ordered:
        return None
    return clamp_settings(
        _num(agent_key("restart_hard_deadline", "HERMES_RESTART_HARD_DEADLINE", 600), 600.0),
        _num(agent_key("restart_stop_reserve", "HERMES_RESTART_STOP_RESERVE", 45), 45.0),
        _num(agent_key("restart_board_budget", "HERMES_RESTART_BOARD_BUDGET", 360), 360.0),
        _num(agent_key("restart_sessions_budget", "HERMES_RESTART_SESSIONS_BUDGET", 90), 90.0),
        ordered=ordered,
        request_completion_cap=_num(
            agent_key("restart_request_completion_cap", "HERMES_RESTART_REQUEST_COMPLETION_CAP", 120), 120.0),
    )


def anchor_deadline(runner, now: float) -> float:
    """Set the request's deadline once (monotonic); every later call returns the same instant.

    Under ``agent.restart_ordered`` the same first call mints the ``restart_id`` (§10) and writes
    the journal's ``request`` line, so every later line and §7.2's settlement have one artifact to
    key on. A second request never moves the deadline and never mints a second id.
    """
    if getattr(runner, "_restart_deadline_at", None) is None:
        settings = runner._restart_phase_settings
        runner._restart_anchor_at = now
        runner._restart_deadline_at = now + settings.deadline_s
        runner._restart_status_published_at = None  # a new request publishes on its first tick
        runner._restart_restart_id = None
        runner._restart_journal_foreign = set()
        runner._restart_journal_hold_keys = set()
        if _ordered(runner):
            from gateway import restart_journal as journal
            runner._restart_restart_id = journal.mint_restart_id()
            journal.write(
                "request", runner._restart_restart_id,
                deadline_s=settings.deadline_s, reserve_s=settings.reserve_s,
                board_s=settings.board_s, sessions_s=settings.sessions_s,
            )
    return runner._restart_deadline_at


def clear_request(runner) -> None:
    """A request that ended without stopping (failed, cancelled): drop deadline and phase."""
    runner._restart_deadline_at = None
    runner._restart_anchor_at = None
    runner._restart_phase = None
    runner._restart_board_parked = False
    runner._restart_sessions_at = None
    runner._restart_status_published_at = None
    runner._restart_restart_id = None
    runner._restart_journal_foreign = set()
    runner._restart_journal_hold_keys = set()


def live_kanban_runs(runner) -> int:
    """The §3 clause-2 census: every live kanban worker on every live board, owned or not.

    Under ``agent.restart_ordered`` this is the union of runs this process owns and every
    ``running`` card whose ``worker_pid`` is alive and still the worker that was spawned — a
    detached worker from a previous gateway generation holds phase 1 open for its full budget
    (§4.4 Change 2). With the flag off it stays today's owned-only count.
    """
    from hermes_cli.kanban_shutdown_park import count_live_runs, count_owned_runs
    if not _ordered(runner):
        return count_owned_runs()
    return count_live_runs()["union"]


def owned_kanban_runs(runner) -> int:
    """Runs THIS process owns (the §5 WARNING tripwire's count; a foreign worker is never it)."""
    from hermes_cli.kanban_shutdown_park import count_owned_runs
    return count_owned_runs()


def _ordered(runner) -> bool:
    settings = getattr(runner, "_restart_phase_settings", None)
    return bool(getattr(settings, "ordered", False))


def decide_phase(runner, now: float) -> str:
    """The phase at ``now`` (monotonic). Never goes backwards.

    Under ``agent.restart_ordered`` the sessions sub-budget is enforced: it starts when SESSIONS
    is entered and returns FORCE when it expires, so a "90 s" phase can no longer run for 478 s
    (§6.1). Flag off keeps today's behaviour (the sub-budget stays inert).
    """
    s = runner._restart_phase_settings
    elapsed = now - runner._restart_anchor_at
    if elapsed >= s.force_at_s:
        return FORCE
    current = getattr(runner, "_restart_phase", None) or BOARD
    if current == SESSIONS:
        if _ordered(runner):
            sessions_at = getattr(runner, "_restart_sessions_at", None)
            if sessions_at is not None and now - sessions_at >= s.sessions_s:
                return FORCE
        return SESSIONS
    if elapsed >= s.board_s or live_kanban_runs(runner) == 0:
        return SESSIONS
    return BOARD


def park_board_stragglers(runner) -> list[dict]:
    """End of the board budget: workers that never reached a safe point are parked (handoff first,
    retry budget untouched), then signalled. Best effort, runs once per request.

    Under ``agent.restart_ordered`` a card whose current run already wrote a ``[handoff]`` keeps
    it — one line naming the budget is appended instead of overwriting the worker's own account
    with ``TIMEOUT_HANDOFF`` (§4.3). Flag off keeps today's unconditional overwrite.

    Ordered also parks through ``park_all_running`` (§4.4 Change 4): a card whose live worker this
    process cannot signal is counted, logged as foreign and left ``running`` — never parked, so no
    second worker is spawned beside a wedged one. Only the owned subset is signalled. Flag off keeps
    ``park_owned_runs_best_effort`` (which silently skips foreign cards), byte-for-byte today.
    """
    if getattr(runner, "_restart_board_parked", False):
        return []
    runner._restart_board_parked = True
    from hermes_cli.kanban_shutdown_park import park_owned_runs_best_effort, signal_parked
    if not _ordered(runner):
        parked = park_owned_runs_best_effort("gateway restart", handoff=TIMEOUT_HANDOFF)
        signal_parked(parked)
        return parked
    from hermes_cli.kanban_shutdown_park import park_all_running
    budget = runner._restart_phase_settings.board_s
    try:
        result = park_all_running(
            "gateway restart", handoff=TIMEOUT_HANDOFF,
            keep_current_handoff=lambda existing: _append_budget_line(existing, budget))
    except Exception as exc:  # a parking failure must not block the restart
        logger.warning("restart: straggler park skipped (%s)", exc, exc_info=True)
        return []
    parked, foreign = result["parked"], result["foreign"]
    journal = _journal()
    restart_id = getattr(runner, "_restart_restart_id", None)
    for item in foreign:
        getattr(runner, "_restart_journal_foreign", set()).add(item["task_id"])
    signal_parked(parked)
    if journal is not None:
        journal.write("park", restart_id,
                      parked=[f"{p['board']}/{p['task_id']}" for p in parked],
                      foreign=[f"{f['board']}/{f['task_id']}" for f in foreign],
                      budget_s=budget)
        if parked:
            journal.write("signal", restart_id,
                          pids=[p.get("pid") for p in parked if p.get("signal", True)])
    return parked


def _append_budget_line(existing: str, budget_s: float) -> str:
    """Append the budget line to a handoff the worker wrote; the worker's account stays intact."""
    return f"{existing}\n\ngateway restart: parked at the {int(budget_s)}s board budget while this handoff was current."


TIMEOUT_HANDOFF = (
    "Parked by the gateway restart: the worker did not reach a safe point within the board budget, "
    "so this run was parked from files. Writes that completed before the pause are on disk; a tool "
    "call that was mid-write may be partial — check the file before re-running it. Resume: re-run "
    "the step you were on."
)
FORCE_HANDOFF = (
    "Parked by the gateway restart deadline: the stop began while this run was in flight. Writes "
    "that completed before the pause are on disk; a tool call that was mid-write may be partial — "
    "check the file before re-running it. Resume: re-run the step you were on."
)

# Prefix ``build_handoff`` (agent/kanban_restart_pause.py) writes; the kill-mid-request e2e uses it
# to prove the park came from the worker, not from the gateway's straggler sweep.
WORKER_HANDOFF_PREFIX = "Paused for a gateway restart"


def tick(runner, now: float) -> str:
    """One wait tick: advance the phase, run the transition side effects, publish.

    Under ``agent.restart_ordered`` the park runs BEFORE the ``sessions`` phase is published
    (§4.4 Change 1): a label that says "sessions" while workers are still being killed is a lie
    the rollout would read as evidence. Flag off keeps today's publish-then-park order.

    Ordered also republishes on every tick, not only on a phase change (§5, l.478): the board
    phase can last ``restart_board_budget`` seconds (360 by default) and nothing else in the
    restart path refreshes ``updated_at``, so a worker's snapshot would go stale under the 120 s
    runtime-status TTL while the deadline is still live. Throttled to at most one write per
    :data:`_REPUBLISH_EVERY_S`; flag off writes only on a phase change, as today.

    Ordered also appends one ``phase`` line per published tick to the drain journal (§10) — ids
    and counts only — so a long board phase leaves a trail instead of a single overwritten slot.
    """
    anchor_deadline(runner, now)
    previous = getattr(runner, "_restart_phase", None)
    phase = decide_phase(runner, now)
    if _ordered(runner) and phase == SESSIONS and previous != SESSIONS:
        if now - runner._restart_anchor_at >= runner._restart_phase_settings.board_s:
            park_board_stragglers(runner)
        _warn_if_runs_live_at_sessions(runner)
    published = False
    if phase != previous:
        runner._restart_phase = phase
        if _ordered(runner) and phase == SESSIONS:
            runner._restart_sessions_at = now  # the sessions sub-budget's origin (§6.1)
        logger.info("Restart phase %s -> %s at +%.1fs of %.0fs: kanban runs live=%s",
                    previous, phase, now - runner._restart_anchor_at,
                    runner._restart_phase_settings.deadline_s, _safe_live(runner))
        runner._scale_to_zero_status("draining", "restart phase: status mark failed")
        published = True
    if not published and _ordered(runner):
        last = getattr(runner, "_restart_status_published_at", None)
        if last is None or now - last >= _REPUBLISH_EVERY_S:
            runner._scale_to_zero_status("draining", "restart phase: status republish failed")
            published = True
    if published and _ordered(runner):
        runner._restart_status_published_at = now
        _journal_tick(runner, now, phase)
    if not _ordered(runner) and now - runner._restart_anchor_at >= runner._restart_phase_settings.board_s:
        park_board_stragglers(runner)
    return phase


def _journal_tick(runner, now: float, phase: str) -> None:
    """One ``phase`` line per published ordered tick, plus the foreign-worker hold (§10)."""
    journal = _journal()
    if journal is None:
        return
    elapsed = round(now - runner._restart_anchor_at, 1)
    restart_id = getattr(runner, "_restart_restart_id", None)
    hold = _foreign_hold(runner, now) if phase == BOARD else {}
    journal.write("phase", restart_id, phase=phase, elapsed_s=elapsed,
                  live_kanban_runs=_safe_live(runner), **hold)
    if phase == FORCE:
        journal.write("force", restart_id, elapsed_s=elapsed,
                      live_kanban_runs=_safe_live(runner))
    if hold:
        # One ``hold`` line per restart: it is the fact that phase 1 was held by a worker this
        # gateway cannot signal, not a per-card census (the per-tick ``phase`` lines already carry
        # the live count, and the card ids are in the ``park`` line's ``foreign`` list).
        seen = getattr(runner, "_restart_journal_hold_keys", None)
        if seen is None:
            seen = runner._restart_journal_hold_keys = set()
        if restart_id not in seen:
            seen.add(restart_id)
            journal.write("hold", restart_id, reason="foreign worker long tool run",
                          **hold)


def _journal():
    """The journal module under the ordered flag, else None (a flag-off gateway writes nothing)."""
    try:
        from gateway import restart_journal

        return restart_journal
    except Exception:  # an unreadable journal module must not hold a restart
        logger.debug("restart journal module unavailable", exc_info=True)
        return None


def _launch_epoch(runner) -> Optional[int]:
    """The runtime epoch of the launch profile's authority — the epoch this process stamped rows with.

    Kept for the journal's legacy ``epoch=`` field. §7.2 does NOT key on it alone: epochs are per
    store (``persistence._runtime_ends``), so one launch epoch compared against every served
    profile's rows both misses the stopped instance's own row on a secondary and lets a stale row
    on any store whose epoch happens to equal it settle. ``_stop_epochs`` is what settlement reads.
    """
    for attr in ("session_authority", "session_authority_launch"):
        authority = getattr(runner, attr, None)
        epoch = getattr(authority, "epoch", None)
        if epoch is not None:
            return int(epoch)
    try:
        from gateway.session_authorities import all_authorities

        for authority in all_authorities(runner):
            epoch = getattr(authority, "epoch", None)
            if epoch is not None:
                return int(epoch)
    except Exception:
        logger.debug("restart: launch epoch read failed", exc_info=True)
    return None


def _stop_epochs(runner) -> dict[str, int]:
    """``{profile_id: owner_epoch}`` of every authority this instance served, for the stop's force line.

    Every profile home has its own ``runtime_epoch`` counter (default 241, ani 245, worker 101 on a
    live multiplexer), so a single launch epoch cannot attribute an ``unknown`` row on a secondary
    to this restart. The stop journals the whole map; boot settlement then compares each row
    against ITS profile's epoch and refuses every profile the stopping process did not serve.
    """
    try:
        from gateway.session_authorities import all_authorities

        epochs: dict[str, int] = {}
        for authority in all_authorities(runner):
            epoch = getattr(authority, "epoch", None)
            profile_id = getattr(authority, "profile_id", None)
            if epoch is not None and profile_id:
                epochs[str(profile_id)] = int(epoch)
        return epochs
    except Exception:  # a runner without authorities: an empty map settles nothing (safe default)
        logger.debug("restart: stop epochs read failed", exc_info=True)
        return {}


def _launch_profile(runner) -> Optional[str]:
    """The launch profile's id, so a legacy ``epoch``-only force line can still name its own store."""
    try:
        authority = getattr(runner, "session_authority", None)
        profile_id = getattr(authority, "profile_id", None)
        if profile_id:
            return str(profile_id)
        from gateway.session_authorities import active_authority

        authority = active_authority(runner)
        profile_id = getattr(authority, "profile_id", None)
        return str(profile_id) if profile_id else None
    except Exception:
        logger.debug("restart: launch profile read failed", exc_info=True)
        return None


def park_at_stop(runner, reason: str) -> list[dict]:
    """The shutdown's kanban park for a phased restart, shared by ``run_shutdown``.

    Flag off (``restart_phased`` on, ``restart_ordered`` off) is today's path byte-for-byte: one
    ``park_owned_runs_best_effort`` call with ``FORCE_HANDOFF``.

    Under ``agent.restart_ordered``: the stop's own journal ``force`` line first (so a process that
    dies mid-park still leaves the artifact §7.2 settles against), then ``park_all_running`` — the
    same §4.4 Change 4 rule the board budget uses, so a card whose live worker this process cannot
    signal is logged and left ``running`` rather than parked into a respawn beside it.

    The stop also writes the voice resume intent (§7.3 Change 2) from the durable last-voice-session
    records, before adapters tear down: an idle overnight session has no lease and no turn in
    flight, so this is the only place its intent can be captured.
    """
    from hermes_cli.kanban_shutdown_park import park_owned_runs_best_effort
    if not _ordered(runner):
        return park_owned_runs_best_effort(reason, handoff=FORCE_HANDOFF)
    restart_id = getattr(runner, "_restart_restart_id", None)
    journal = _journal()
    if journal is not None:
        journal.write("force", restart_id, reason=reason,
                      phase=getattr(runner, "_restart_phase", None), epoch=_launch_epoch(runner),
                      epochs=_stop_epochs(runner), launch_profile=_launch_profile(runner))
    _write_voice_intent(restart_id)
    from hermes_cli.kanban_shutdown_park import park_all_running, signal_parked
    try:
        result = park_all_running(reason, handoff=FORCE_HANDOFF)
    except Exception as exc:  # a parking failure must never block a shutdown
        logger.warning("kanban park: stop-time park skipped (%s)", exc, exc_info=True)
        return []
    signal_parked(result["parked"])
    return result["parked"]


def _write_voice_intent(restart_id: Optional[str]) -> None:
    """§7.3 Change 2: capture the overnight voice session's intent at the stop; never raises."""
    try:
        from gateway import restart_resume

        restart_resume.write_resume_intent(restart_id)
    except Exception:
        logger.warning("restart: voice resume intent write failed", exc_info=True)


def _foreign_hold(runner, now: float) -> dict:
    """The foreign workers still live at this tick — the reason phase 1 cannot end early (§4.4.4).

    Recorded once per restart in the journal (``hold``), so the rollout's evidence shows WHY a
    board phase ran to its budget: a worker this gateway cannot signal.
    """
    try:
        from hermes_cli.kanban_shutdown_park import count_live_runs

        census = count_live_runs()
    except Exception:  # an unreadable board means no hold verdict either way
        logger.debug("foreign-worker census failed", exc_info=True)
        return {}
    foreign_live = census["live"] - census["owned"]
    if foreign_live <= 0:
        return {}
    return {"foreign_live": foreign_live, "owned_live": census["owned"],
            "held_elapsed_s": round(now - runner._restart_anchor_at, 1)}


def _warn_if_runs_live_at_sessions(runner) -> None:
    """The rollout's tripwire (§5): ``sessions`` published with an OWNED run still live.

    Counted on owned runs only: a foreign worker is deliberately left ``running`` (§4.4 Change 4),
    so it must not trip a warning that would read as this gateway's ordering violation.
    """
    try:
        live = owned_kanban_runs(runner)
    except (OSError, ImportError):  # the board is unreadable: no tripwire verdict either way
        return
    if live:
        logger.warning("restart ordering violated: sessions phase with %s live kanban run(s)", live)


def published_phase_fields(runner) -> dict:
    """The runtime-status fields the phase publisher writes (§8, r1 I1).

    The mode travels with the phase, so a reader never sees "phase without mode": every
    agent-side ordered checkpoint keys on ``restart_ordered``, never on the bare existence of a
    phase (which is published whenever ``restart_phased`` is on). ``restart_deadline_at`` is the
    published WALL-CLOCK deadline (monotonic anchor converted at write time), which is what an
    agent in another process can compare against its own clock (§5).
    """
    import time as _time

    deadline = runner._restart_deadline_at
    settings = runner._restart_phase_settings
    return {
        "restart_phase": getattr(runner, "_restart_phase", None),
        "restart_deadline_at": None if deadline is None else round(_time.time() + deadline - _time.monotonic(), 1),
        "restart_ordered": bool(settings is not None and getattr(settings, "ordered", False)),
    }


def _safe_live(runner) -> Any:
    try:
        return live_kanban_runs(runner)
    except Exception:  # a log/journal field: "unknown" is the honest value
        logger.debug("live kanban count failed", exc_info=True)
        return "unknown"
