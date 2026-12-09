"""A person's ``unknown`` turn on a session nobody is watching settles after a bounded grace.

Boot recovery fences every turn the previous owner lost ``unknown`` (``recover_session_inputs``),
and from then on every claim on that session raises ``AuthorityRefusal('unknown_execution')``: the
whole FIFO is paused. Three escapes existed and all are narrow — a human's Discard
(``prompt.resolve_unknown`` / ``hermes sessions discard``), the last viewer's close (which refuses
``ORPHAN_REASONS`` on purpose), and unattended automation (a cron run, a webhook delivery, a Kanban
attempt). A person's turn on a headless surface (api_server, the relay, any session with no viewer)
had no settler at all, so one restart mid-turn froze it until an operator noticed. Measured
2026-12-08: the didi relay session sat paused 15:53 -> 21:49 with three messages queued behind it,
and four more profile sessions were frozen across the fleet.

This sweep arms one bounded timer when the pause is found (boot, and the drain's own pause). At the
fire it settles the row exactly as Discard does — terminal ``interrupted``, never replayed, a
transcript notice committed in the same write — but only while every safety condition still holds:

* the row is still ``unknown`` and was stamped by an epoch that is gone (``owner_epoch`` != this
  owner's epoch): a row this owner fenced may still belong to a turn it is running;
* no admission is ``started`` on the session (a live claim, or one this owner will settle itself);
* no subscriber is attached (a viewer is the person who could Discard it; one that attaches inside
  the grace re-arms a fresh window instead);
* no worker is ``registered`` or ``running`` on the session or its physical target (the live owner
  may still be running that work);
* the session is not a history mount, and this authority is not retiring.

The resolution itself reschedules the FIFO (``SessionAuthority._resolved_unknown``), so the input
queued behind the lost turn runs.
"""
from __future__ import annotations

import asyncio
import logging

from gateway.session_contract import SessionRef
from gateway.session_history_mount import is_history_mount
from gateway.session_persistence import authority_persistence
from persistence.core.errors import AuthorityRefusal

logger = logging.getLogger(__name__)


def orphan_unknown_grace(authority) -> float:
    """Blocking: ``sessions.orphan_unknown_grace_s`` of the profile that owns *authority*'s store.
    Unset, the built-in default applies; ``0`` never settles one (a person resolves it by hand)."""
    from hermes_cli.config_defaults import DEFAULT_CONFIG
    from hermes_cli.config_effective import load_user_config_effective
    default = DEFAULT_CONFIG['sessions']['orphan_unknown_grace_s']
    home = authority_persistence(authority).scope.profile_dir
    # No ``profile_env_scope`` here: that enters ``gateway.run``'s module import (a boot-time
    # ``hermes_bootstrap`` dependency sync) on whatever thread reads this, which is a worker
    # thread at boot and an unwanted side effect for a bare float. ``${VAR}`` refs still expand
    # against the process env, which for a single-profile gateway already is the profile's.
    config = load_user_config_effective(home / 'config.yaml')
    sessions = config.get('sessions') if isinstance(config, dict) else None
    if isinstance(sessions, dict) and 'orphan_unknown_grace_s' in sessions:
        try:
            return max(0.0, float(sessions['orphan_unknown_grace_s']))
        except (TypeError, ValueError):
            return default
    return default


def _retired(authority):
    return authority.retiring or authority.retired


async def settle_orphaned_unknown(authority, ref) -> int:
    """Resolve every ``unknown`` admission on *ref*'s session that a dead owner left, when nothing
    can still be running it. Returns how many settled; 0 leaves the FIFO paused as before."""
    live = authority.sessions.get(ref.session_id)
    if live is not None and (live.subscribers or is_history_mount(live)):
        return 0
    if live is not None:
        with live.event_stream.lock:
            if live.event_stream.execution:
                return 0  # a turn is running in this owner: nothing here is orphaned
    store = authority_persistence(authority)
    rows = await asyncio.to_thread(store.admissions.list, session_id=ref.session_id)
    unknown = [row for row in rows if row.status == 'unknown']
    if not unknown:
        return 0
    if any(row.status == 'started' for row in rows):
        return 0  # a live claim: its owner settles or Discards it
    if any(row.owner_epoch == authority.epoch for row in unknown):
        return 0  # this owner's own fence: only its own paths may settle that row
    if await asyncio.to_thread(store.admissions.live_worker_states, session_id=ref.session_id):
        return 0  # a worker registered or running now may still be producing the turn
    from agent.turn_failure_copy import INTERRUPTED_TURN_NOTICE
    settled = 0
    for row in unknown:
        try:
            if live is None:
                # Nothing is mounted to reschedule: the FIFO drains when its session next mounts.
                await asyncio.to_thread(store.admissions.resolve_unknown, epoch=authority.epoch,
                                        admission_id=row.admission_id, generation=row.generation,
                                        notice=INTERRUPTED_TURN_NOTICE)
            else:
                await authority.resolve_unknown_as_owner(ref, row.admission_id, row.generation,
                                                         notice=INTERRUPTED_TURN_NOTICE)
        except AuthorityRefusal as exc:
            logger.warning('Orphaned unknown admission %s on %s left paused: %s',
                           row.admission_id, ref.session_id, exc.reason)
            continue
        settled += 1
        logger.info('Orphaned unknown admission %s on session %s settled interrupted (not replayed)',
                    row.admission_id, ref.session_id)
    return settled


def arm_orphaned_unknown_sweep(authority, session_id, *, grace):
    """Arm one timer for *session_id* unless one is already pending; *grace* <= 0 arms nothing."""
    if grace <= 0 or _retired(authority) or session_id in authority.orphan_unknown_sweeps:
        return
    authority.orphan_unknown_sweeps[session_id] = asyncio.get_running_loop().call_later(
        grace, _fire_orphaned_unknown, authority, session_id, grace)


async def arm_orphaned_unknown_sweep_async(authority, session_id):
    """Read the profile's grace off the loop, then arm (the drain's pause path)."""
    grace = await asyncio.to_thread(orphan_unknown_grace, authority)
    arm_orphaned_unknown_sweep(authority, session_id, grace=grace)


def _fire_orphaned_unknown(authority, session_id, grace):
    authority.orphan_unknown_sweeps.pop(session_id, None)
    if _retired(authority):
        return
    live = authority.sessions.get(session_id)
    if live is not None and live.subscribers:
        # A viewer is attached: it is the person who can Discard it. Give the full grace again
        # after it leaves, rather than resolving under a window it was never absent for.
        arm_orphaned_unknown_sweep(authority, session_id, grace=grace)
        return
    from gateway.session_runtime_workers import track_mutation
    track_mutation(authority, settle_orphaned_unknown(
        authority, SessionRef(authority.profile_id, session_id)))


async def arm_boot_orphaned_unknowns(authority) -> int:
    """Boot, after the sessions are restored: arm the sweep for every session holding a dead-epoch
    ``unknown`` admission. A session with nothing queued behind it runs no drain, so nothing else
    would ever notice it; its next input would find the FIFO still paused. A headless session
    (api_server, the relay) may not be mounted at all: its row is settled through the store and
    its FIFO drains whenever that session next mounts, so no live entry is required here."""
    store = authority_persistence(authority)
    rows = await asyncio.to_thread(store.admissions.list_unknown)
    candidates = [row.target_session_id for row in rows if row.owner_epoch != authority.epoch]
    if not candidates:
        return 0
    grace = await asyncio.to_thread(orphan_unknown_grace, authority)
    if grace <= 0:
        return 0
    armed = 0
    for session_id in dict.fromkeys(candidates):
        live = authority.sessions.get(session_id)
        if live is not None and is_history_mount(live):
            continue
        arm_orphaned_unknown_sweep(authority, session_id, grace=grace)
        armed += 1
    if armed:
        logger.info('Armed %d orphaned-unknown sweep(s) after boot', armed)
    return armed
