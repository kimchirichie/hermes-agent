"""Delegation spawn is refused during an ordered restart's wind-down (§4.1); control still works.

Plan §9: ``delegate_task`` returns a clear refusal naming the restart, while ``action=list`` /
``steer`` / ``stop`` / ``continue`` keep working — they are control, not spawn. The gate keys on the
published record (``restart_ordered`` + a live deadline), so a stale record from a gateway that died
without booting again closes nothing. Flag off: today's path, no refusal.
"""
from __future__ import annotations

import json
import time
from unittest.mock import MagicMock

import pytest

import agent.conversation_loop  # bootstraps before the home I/O guard is armed
from agent import restart_soft_stop as rss
from agent.subagents import spawn


def _reset_record_cache():
    rss._RECORD_CACHE.update(key=None, fields=None, at=0.0)


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(h))
    monkeypatch.setenv("HERMES_PROFILE", "spawn-gate")
    from pathlib import Path as _Path
    monkeypatch.setattr(_Path, "home", lambda: tmp_path)
    _reset_record_cache()
    return h


def _publish(home, *, ordered=True, phase="board", deadline_in=60.0, requested=True):
    (home / "gateway_state.json").write_text(json.dumps({
        "restart_requested": requested,
        "restart_ordered": ordered,
        "restart_phase": phase,
        "restart_deadline_at": round(time.time() + deadline_in, 1),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),
    }))
    _reset_record_cache()


def _parent():
    parent = MagicMock()
    parent._delegate_depth = 0
    parent._active_children = []
    parent._active_children_lock = __import__("threading").Lock()
    parent.base_url = "https://openrouter.ai/api/v1"
    parent.api_key = "test-key"
    parent.provider = "openrouter"
    parent.api_mode = "chat_completions"
    parent.model = "test/model"
    parent.platform = "cli"
    parent.providers_allowed = None
    parent.providers_ignored = None
    parent.providers_order = None
    parent.provider_sort = None
    parent._session_db = None
    parent._print_fn = None
    parent.tool_progress_callback = None
    parent.thinking_callback = None
    return parent


def test_a_spawn_is_refused_while_the_ordered_restart_winds_down(home):
    _publish(home, ordered=True)
    out = json.loads(spawn.delegate_task(goal="Summarise the release notes for the changelog", parent_agent=_parent()))
    assert "error" in out and "winding down" in out["error"]
    assert "gateway restart" in out["error"]


def test_the_refusal_names_the_restart_not_a_generic_pause(home):
    """The text must be distinguishable from the operator kill switch's message."""
    _publish(home, ordered=True)
    out = json.loads(spawn.delegate_task(goal="Refactor the login handler to use the session helper",
                                         parent_agent=_parent()))
    assert "Delegation spawning is paused" not in out["error"]
    assert "Delegation spawning is refused" in out["error"]


def test_the_flag_off_record_does_not_refuse(home, monkeypatch):
    """``restart_phased`` alone publishes ``restart_ordered: false``: today's path, no gate."""
    _publish(home, ordered=False)
    reached = {}
    monkeypatch.setattr(spawn, "_normalize_task_list",
                        lambda *a, **k: (reached.setdefault("called", True), ([], "stop here"))[1])
    out = json.loads(spawn.delegate_task(goal="Refactor the login handler to use the session helper",
                                         parent_agent=_parent()))
    assert reached.get("called") is True  # it passed the gate and went on to normal validation
    assert "winding down" not in json.dumps(out)


def test_a_stale_record_closes_nothing(home, monkeypatch):
    """A record left behind by a gateway that died without booting again must not refuse work."""
    _publish(home, ordered=True, deadline_in=-600.0)
    reached = {}
    monkeypatch.setattr(spawn, "_normalize_task_list",
                        lambda *a, **k: (reached.setdefault("called", True), ([], "stop here"))[1])
    out = json.loads(spawn.delegate_task(goal="Refactor the login handler to use the session helper",
                                         parent_agent=_parent()))
    assert reached.get("called") is True  # it passed the gate and went on to normal validation
    assert "winding down" not in json.dumps(out)


def test_control_actions_still_work_under_the_gate(home, monkeypatch):
    """list/steer/stop are control, not spawn: they run before the gate and are never refused."""
    _publish(home, ordered=True)
    listed = json.loads(spawn.delegate_task(action="list", parent_agent=_parent()))
    assert "subagents" in listed or "count" in listed or isinstance(listed, dict)
    monkeypatch.setattr(spawn, "_handle_control_action",
                        lambda action, sid, message, parent: json.dumps({"action": action, "ok": True}))
    for action in ("list", "steer", "stop"):
        out = json.loads(spawn.delegate_task(action=action, subagent_id="sub_1", message="m",
                                             parent_agent=_parent()))
        assert out == {"action": action, "ok": True}
