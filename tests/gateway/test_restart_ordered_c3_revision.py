"""C3 revision r1 (review t_08ca63a0): the two criticals, proven against the real machinery.

C1: a LOCAL (voice) resume turn must be an authority admission — ``LocalSessionAdapter`` has no
message handler, so ``handle_message`` drops the event and the settle path lied about scheduling it.
C2: an ``unknown`` admission is settled only against the epoch the stopping process recorded for ITS
OWN profile store; one launch epoch compared against every served profile resurrects foreign rows.
"""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

import gateway.run  # (bootstrap import must precede the home I/O guard)
from gateway import restart_resume as rr


# ── C1: the LOCAL resume turn is committed, not handed to a handler-less adapter ───────────────

@pytest.mark.asyncio
async def test_a_local_resume_turn_is_committed_as_an_authority_admission(tmp_path, monkeypatch):
    """§7.3 Change 3 on the real LOCAL adapter: the turn reaches the session FIFO as a durable row.

    The reviewer's probe showed ``handle_message`` logging "no gateway message handler" and returning
    while ``scheduled`` was reported True. The fix commits ``local_automation_v1`` through
    ``admit_route_wake`` (the LOCAL push-wake pattern), so the row is durable and runs once.
    """
    from gateway.config import GatewayConfig, Platform
    from gateway.run import GatewayRunner
    from gateway.session_authority import initialize_session_authority
    from gateway.session_local_recovery import local_adapter
    from persistence_assembly import close_stores_under, open_persistence, profile_scope
    from tests.gateway.test_session_end_delegations import _local

    monkeypatch.setattr("hermes_constants.get_default_hermes_root", lambda *a, **k: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr("hermes_cli.profiles.get_profile_dir", lambda name: tmp_path)
    runner, authority, ref, _actor = await _local(tmp_path, monkeypatch)
    adapter = local_adapter(authority)
    runner.adapters = {Platform.LOCAL: adapter}
    runner._running = True
    runner._draining = False
    entry = runner.session_store.lookup_by_session_key(authority.sessions[ref.session_id].route)
    assert entry is not None
    assert adapter._message_handler is None  # the adapter that DROPS a handle_message

    source = authority.sessions[ref.session_id].source
    admitted = await rr._admit_local_resume_turn(runner, entry, source)
    assert admitted is True, "the LOCAL resume turn was not committed to the session FIFO"
    rows = [r for r in authority.persistence.admissions.list(session_id=ref.session_id, pending_only=False)
            if "local_automation_v1" in r.payload]
    assert len(rows) == 1
    descriptor = rows[0].payload["local_automation_v1"]
    assert json.loads(descriptor["identity"])[0] == "restart-resume"
    assert rows[0].status == "queued"
    assert rows[0].target_session_id == ref.session_id
    close_stores_under(tmp_path)


@pytest.mark.asyncio
async def test_a_local_resume_turn_reports_false_when_the_authority_refuses(tmp_path, monkeypatch):
    """A draining gateway refuses the admission, and the caller keeps the marker pending."""
    from gateway.config import GatewayConfig, Platform
    from gateway.run import GatewayRunner
    from gateway.session_authority import initialize_session_authority
    from gateway.session_local_recovery import local_adapter
    from persistence_assembly import close_stores_under, open_persistence, profile_scope
    from tests.gateway.test_session_end_delegations import _local

    monkeypatch.setattr("hermes_constants.get_default_hermes_root", lambda *a, **k: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr("hermes_cli.profiles.get_profile_dir", lambda name: tmp_path)
    runner, authority, ref, _actor = await _local(tmp_path, monkeypatch)
    adapter = local_adapter(authority)
    runner.adapters = {Platform.LOCAL: adapter}
    runner._draining = True  # a restart's drain refuses new admissions
    entry = runner.session_store.lookup_by_session_key(authority.sessions[ref.session_id].route)
    admitted = await rr._admit_local_resume_turn(runner, entry, authority.sessions[ref.session_id].source)
    assert admitted is False
    assert [r for r in authority.persistence.admissions.list(session_id=ref.session_id, pending_only=False)] == []
    close_stores_under(tmp_path)


@pytest.mark.asyncio
async def test_a_bare_runner_without_an_authority_keeps_the_adapter_path(tmp_path, monkeypatch):
    """No served authority: ``_admit_local_resume_turn`` returns None, so the caller's old path runs."""
    from gateway.config import Platform
    from gateway.session import SessionEntry, SessionSource

    now = time.time()
    source = SessionSource(platform=Platform.LOCAL, chat_id="voice-1", user_id="owner", chat_type="dm")
    entry = SessionEntry("agent:main:local:voice-1", "sid-voice", now, now, origin=source, platform=Platform.LOCAL)
    monkeypatch.setattr("hermes_cli.profiles.get_profile_dir", lambda name: tmp_path)
    runner = SimpleNamespace(session_authority=None)
    assert await rr._admit_local_resume_turn(runner, entry, source) is None


# ── C2: settlement compares each row against its OWN profile's epoch ──────────────────────────

def test_unknown_settlement_uses_the_rows_own_profile_epoch():
    """Epochs are per store: ani's own stopped row settles; a stale row on any store does not."""
    now = time.time()
    force = {"epoch": 241, "epochs": {"default": 241, "ani": 245}, "at": now - 30}
    ani_row_this_restart = SimpleNamespace(owner_epoch=245, generation=1)
    ani_row_stale = SimpleNamespace(owner_epoch=241, generation=1)
    default_row = SimpleNamespace(owner_epoch=241, generation=1)
    assert rr.unknown_admission_eligible(ani_row_this_restart, force, now=now, window=3600,
                                         profile_id="ani")
    assert not rr.unknown_admission_eligible(ani_row_stale, force, now=now, window=3600,
                                             profile_id="ani")
    assert rr.unknown_admission_eligible(default_row, force, now=now, window=3600,
                                         profile_id="default")
    # A profile the stopping process did not serve is never eligible, whatever its epoch says.
    assert not rr.unknown_admission_eligible(SimpleNamespace(owner_epoch=241, generation=1), force,
                                             now=now, window=3600, profile_id="gm-oap")
    # An unnamed profile cannot be attributed: refuse rather than guess.
    assert not rr.unknown_admission_eligible(default_row, force, now=now, window=3600)


def test_a_legacy_epoch_only_force_line_speaks_for_its_launch_profile_only():
    """A journal line written before the per-profile map carries only the launch epoch."""
    now = time.time()
    force = {"epoch": 241, "at": now - 30, "launch_profile": "default"}
    assert rr.unknown_admission_eligible(SimpleNamespace(owner_epoch=241, generation=1), force,
                                         now=now, window=3600, profile_id="default")
    assert not rr.unknown_admission_eligible(SimpleNamespace(owner_epoch=241, generation=1), force,
                                             now=now, window=3600, profile_id="ani")
    unlabelled = {"epoch": 241, "at": now - 30}
    assert not rr.unknown_admission_eligible(SimpleNamespace(owner_epoch=241, generation=1), unlabelled,
                                             now=now, window=3600, profile_id="default")


def test_the_stop_journals_every_served_profiles_epoch(tmp_path, monkeypatch):
    """``park_at_stop`` writes the map, and ``_force_epoch`` reads it back with the stop's id."""
    from gateway import restart_journal as journal
    from gateway import restart_phases as rp

    monkeypatch.setattr("hermes_constants.get_default_hermes_root", lambda *a, **k: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    default = SimpleNamespace(epoch=241, profile_id="default")
    ani = SimpleNamespace(epoch=245, profile_id="ani")
    runner = SimpleNamespace(session_authority=default, session_authorities=[default, ani],
                             _restart_restart_id="RID-EPOCHS", _restart_phase="force",
                             _restart_phase_settings=rp.PhaseSettings(600, 45, 360, 90, True, 120))
    monkeypatch.setattr(rp, "_ordered", lambda r: True)
    monkeypatch.setattr(rp, "_write_voice_intent", lambda restart_id: None)
    monkeypatch.setattr("hermes_cli.kanban_shutdown_park.park_all_running",
                        lambda reason, handoff=None: {"parked": []})
    monkeypatch.setattr("hermes_cli.kanban_shutdown_park.signal_parked", lambda parked: None)
    rp.park_at_stop(runner, "gateway restart")

    force = rr._force_epoch("RID-EPOCHS")
    assert force is not None
    assert force["epochs"] == {"default": 241, "ani": 245}
    assert force["launch_profile"] == "default"
    assert rr.unknown_admission_eligible(SimpleNamespace(owner_epoch=245, generation=1), force,
                                         now=time.time(), window=3600, profile_id="ani")
    assert not rr.unknown_admission_eligible(SimpleNamespace(owner_epoch=245, generation=1), force,
                                             now=time.time(), window=3600, profile_id="default")
    assert rr._force_epoch("RID-OTHER") is None
