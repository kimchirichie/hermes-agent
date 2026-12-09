"""A person's ``unknown`` turn on a session nobody is watching settles after a bounded grace.

Boot recovery fences every turn the previous owner lost ``unknown`` (``recover_session_inputs``)
and from then on every claim on that session raises ``AuthorityRefusal('unknown_execution')``:
the whole FIFO is paused. Three escapes existed and all were narrow — a human's Discard, the last
viewer's close (which refuses ``ORPHAN_REASONS`` on purpose), and unattended automation. A person's
turn on a headless surface (api_server, the relay, any session with no viewer) had no settler at
all. Measured 2026-12-08: the didi relay session sat paused 15:53 -> 21:49 with three messages
queued behind it, and four more profile sessions were frozen across the fleet.

``gateway/session_orphaned_unknown`` arms one bounded timer when the pause is found (boot, and the
drain's own pause). At the fire it settles the row exactly as Discard does — terminal
``interrupted``, never replayed, a transcript notice committed in the same write — but only while
the epoch fence, the subscriber check and the live-worker check still hold.

Real ``SessionStore`` SQLite, two real owner epochs; no store monkeypatching.
"""
# Imported before the per-test real-home I/O guard installs: a checkout that lives inside the
# real ``~/.hermes`` (the operator's install) makes ``gateway.run``'s first import read the install
# manifest, which the guard would refuse as real-home I/O. Caching the module here is harmless in
# CI, where the checkout is outside the home.
import asyncio
import hermes_bootstrap
import queue
from types import SimpleNamespace

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.session import SessionSource, SessionStore
from gateway.session_authority import LiveSession, initialize_session_authority
from gateway.session_contract import SessionRef, Submission
from gateway.session_controls import AuthorityConnection
from tests.fixtures.storage_read import transcript_rows
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.waiting import async_wait_until

GRACE = 0.05


class Peer:
    def __init__(self):
        self.frames = queue.Queue()

    def write(self, frame):
        self.frames.put(frame)
        return True


def _runner(tmp_path, monkeypatch, executed):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    store = SessionStore(tmp_path / 'sessions', GatewayConfig())

    async def answer(event):
        from gateway.session_results import execution_result
        executed.append(event.text)
        execution_result.get()['result'] = {'final_response': 'ACK_' + event.text, 'completed': True, 'messages': []}
        return 'ACK_' + event.text

    runner = SimpleNamespace(_session_db=store.persistence, session_store=store, _draining=False,
                             _handle_message=answer, _adapter_for_source=lambda source: None)
    return store, runner


def _write_grace(store):
    (store.persistence.scope.profile_dir / 'config.yaml').write_text(
        f'sessions:\n  orphan_unknown_grace_s: {GRACE}\n')


def _statuses(db):
    return {r.admission_id: (r.status, r.outcome) for r in db.admissions.list(session_id='s', pending_only=False)}


async def _lost_person_head(tmp_path, monkeypatch, executed, followers=1):
    """Owner 1 admits a person's head plus *followers*, claims the head, dies. Owner 2 starts on the
    same store with a short grace. Returns (store, owner2, head_id, follower_ids)."""
    store, runner = _runner(tmp_path, monkeypatch, executed)
    db = store.persistence
    source = SessionSource(platform=Platform.TELEGRAM, chat_id='gw-orphan')
    seed_session(db, 's', 'telegram')
    first = await initialize_session_authority(runner, profile_id='p', instance_id='owner-1')
    first.sessions['s'] = LiveSession(source, 's')
    ref = SessionRef('p', 's')
    actor = AuthorityConnection(first, Peer(), {'user_id': 'human'}).actor
    first._schedule = lambda ref: None
    head = await first.submit(actor, Submission('head', ref, {'text': 'HEAD'}, 'queue'))
    follower_ids = []
    for index in range(followers):
        follower = await first.submit(actor, Submission(f'follower-{index}', ref,
                                                        {'text': f'FOLLOWER_{index}'}, 'queue'))
        follower_ids.append(follower.admission_id)
    claimed = db.admissions.claim(epoch=first.epoch, session_id='s')
    assert claimed.admission_id == head.admission_id
    seed_messages(db, 's', {'role': 'user', 'content': 'HEAD'})  # the lost turn got as far as its user row
    _write_grace(store)
    second = await initialize_session_authority(runner, profile_id='p', instance_id='owner-2')
    second.sessions['s'] = LiveSession(source, 's')
    return store, second, head.admission_id, follower_ids


def _notices(db):
    return [m['content'] for m in transcript_rows(db, 's') if m.get('display_kind') == 'failed_turn']


async def _drain(authority):
    live = authority.sessions['s']
    await async_wait_until(lambda: live.task is not None and live.task.done(), what='drain finished')


async def _wait_out(seconds):
    """Poll the loop until *seconds* of wall clock have passed, so every armed grace window has
    had its chance to fire. A poll loop under a deadline, not a fixed sleep (HX013): the point is
    to prove nothing happened while the window elapsed."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    await async_wait_until(lambda: loop.time() >= deadline, timeout=seconds * 4,
                           what='the grace windows to pass')


@pytest.mark.asyncio
async def test_fenced_unknown_with_no_viewer_settles_and_the_queued_successor_runs(tmp_path, monkeypatch):
    executed = []
    store, authority, head_id, (follower_id,) = await _lost_person_head(tmp_path, monkeypatch, executed)
    db = authority.persistence
    try:
        await async_wait_until(lambda: _statuses(db)[head_id] == ('terminal', 'interrupted'), what='settled')
        await _drain(authority)
        # The successor ran exactly once; the lost input was never replayed.
        assert executed == ['FOLLOWER_0']
        assert _statuses(db)[follower_id] == ('terminal', 'completed')
        assert any('send it again' in n.lower() for n in _notices(db)), _notices(db)
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_a_live_subscriber_inside_the_grace_keeps_it_paused(tmp_path, monkeypatch):
    executed = []
    store, authority, head_id, (follower_id,) = await _lost_person_head(tmp_path, monkeypatch, executed)
    db = authority.persistence
    live = authority.sessions['s']
    live.subscribers['viewer'] = object()
    try:
        # Several grace windows pass with a viewer attached: the person can still Discard it.
        await _wait_out(GRACE * 6)  # several grace windows pass
        assert _statuses(db)[head_id] == ('unknown', None)
        assert _statuses(db)[follower_id] == ('queued', None)
        assert executed == []
        # The viewer leaves: the next window settles it and the FIFO drains.
        live.subscribers.clear()
        await async_wait_until(lambda: _statuses(db)[head_id] == ('terminal', 'interrupted'), what='settled')
        await _drain(authority)
        assert executed == ['FOLLOWER_0']
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_an_unknown_owned_by_the_current_epoch_never_settles(tmp_path, monkeypatch):
    executed = []
    store, runner = _runner(tmp_path, monkeypatch, executed)
    db = store.persistence
    seed_session(db, 's', 'telegram')
    authority = await initialize_session_authority(runner, profile_id='p', instance_id='owner-1')
    authority.sessions['s'] = LiveSession(SessionSource(platform=Platform.TELEGRAM, chat_id='gw-orphan'), 's')
    ref = SessionRef('p', 's')
    actor = AuthorityConnection(authority, Peer(), {'user_id': 'human'}).actor
    authority._schedule = lambda ref: None
    try:
        head = await authority.submit(actor, Submission('head', ref, {'text': 'HEAD'}, 'queue'))
        follower = await authority.submit(actor, Submission('follower', ref, {'text': 'FOLLOWER'}, 'queue'))
        claimed = db.admissions.claim(epoch=authority.epoch, session_id='s')
        assert db.admissions.mark_unknown(epoch=authority.epoch, admission_id=claimed.admission_id,
                                          generation=claimed.generation) == 'unknown'
        from gateway.session_orphaned_unknown import arm_orphaned_unknown_sweep_async
        await arm_orphaned_unknown_sweep_async(authority, 's')
        await _wait_out(GRACE * 6)  # several grace windows pass
        # This owner stamped the row: it may still be running it, so the sweep must leave it alone.
        assert _statuses(db)[head.admission_id] == ('unknown', None)
        assert _statuses(db)[follower.admission_id] == ('queued', None)
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_a_live_worker_keeps_it_paused_until_it_finishes(tmp_path, monkeypatch):
    executed = []
    store, authority, head_id, (follower_id,) = await _lost_person_head(tmp_path, monkeypatch, executed)
    db = authority.persistence
    # A live worker registered by THIS owner over the session's lineage. The admission gate refuses
    # registering one while an ``unknown`` is open, so the row is seeded directly (scratch state).
    from tests.fixtures.storage_holder import raw_holder
    holder = raw_holder(db)
    holder._execute_write(lambda conn: conn.execute(
        "INSERT INTO worker_executions(execution_id,session_id,kind,owner_epoch,generation,status,adoption_digest) "
        "VALUES('worker-live','s','compute',?,1,'registered','digest')", (authority.epoch,)))
    try:
        await _wait_out(GRACE * 6)  # several grace windows pass
        assert _statuses(db)[head_id] == ('unknown', None)
        assert _statuses(db)[follower_id] == ('queued', None)
        # The worker finishes: re-arm, and the row settles on the next window.
        holder._execute_write(lambda conn: conn.execute(
            "UPDATE worker_executions SET status='terminal' WHERE execution_id='worker-live'"))
        from gateway.session_orphaned_unknown import arm_orphaned_unknown_sweep_async
        await arm_orphaned_unknown_sweep_async(authority, 's')
        await async_wait_until(lambda: _statuses(db)[head_id] == ('terminal', 'interrupted'), what='settled')
        await _drain(authority)
        assert executed == ['FOLLOWER_0']
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_a_headless_session_not_mounted_at_boot_still_settles(tmp_path, monkeypatch):
    """api_server / relay: the session has no live entry at boot, so only the store path can
    settle it. Its FIFO drains when it next mounts."""
    executed = []
    store, runner = _runner(tmp_path, monkeypatch, executed)
    db = store.persistence
    seed_session(db, 's', 'telegram')
    first = await initialize_session_authority(runner, profile_id='p', instance_id='owner-1')
    first.sessions['s'] = LiveSession(SessionSource(platform=Platform.TELEGRAM, chat_id='gw-orphan'), 's')
    ref = SessionRef('p', 's')
    actor = AuthorityConnection(first, Peer(), {'user_id': 'human'}).actor
    first._schedule = lambda ref: None
    head = await first.submit(actor, Submission('head', ref, {'text': 'HEAD'}, 'queue'))
    follower = await first.submit(actor, Submission('follower', ref, {'text': 'FOLLOWER'}, 'queue'))
    claimed = db.admissions.claim(epoch=first.epoch, session_id='s')
    assert claimed.admission_id == head.admission_id
    seed_messages(db, 's', {'role': 'user', 'content': 'HEAD'})
    _write_grace(store)
    try:
        second = await initialize_session_authority(runner, profile_id='p', instance_id='owner-2')
        # No viewer ever mounts this session.
        assert 's' not in second.sessions
        await async_wait_until(lambda: _statuses(db)[head.admission_id] == ('terminal', 'interrupted'),
                               what='settled')
        assert _statuses(db)[follower.admission_id] == ('queued', None)
        assert any('send it again' in n.lower() for n in _notices(db)), _notices(db)
        # The queued input drains once the session mounts.
        second.sessions['s'] = LiveSession(SessionSource(platform=Platform.TELEGRAM, chat_id='gw-orphan'), 's')
        second._schedule(SessionRef('p', 's'))
        await _drain(second)
        assert executed == ['FOLLOWER']
        assert _statuses(db)[follower.admission_id] == ('terminal', 'completed')
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_the_didi_2026_12_08_freeze_replays_green(tmp_path, monkeypatch):
    """The measured case: a person's turn lost across a restart fences ``unknown`` and pauses the
    session; three messages queued behind it. The sweep settles it interrupted and all three run,
    in order, exactly once."""
    executed = []
    store, authority, head_id, follower_ids = await _lost_person_head(tmp_path, monkeypatch, executed, followers=3)
    db = authority.persistence
    try:
        assert len(follower_ids) == 3
        await async_wait_until(lambda: _statuses(db)[head_id] == ('terminal', 'interrupted'), what='settled')
        await _drain(authority)
        assert executed == ['FOLLOWER_0', 'FOLLOWER_1', 'FOLLOWER_2']
        for follower_id in follower_ids:
            assert _statuses(db)[follower_id] == ('terminal', 'completed')
        # Nothing is left open: the session's FIFO is clean.
        assert [r for r in db.admissions.list(session_id='s', pending_only=False) if r.status != 'terminal'] == []
    finally:
        store.close_all_db_handles()
