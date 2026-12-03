"""Async completion turns are spoken while — and only while — a live voice session is open.

Bug 1: an ``[ASYNC DELEGATION BATCH COMPLETE …]`` notice that lands during a live voice
conversation is the one turn the user did not speak. It must come back as a spoken headline plus
a silent detail card (MODE=voice), and as plain text the moment the session closes or its lease
expires. Typed turns never consult the lease: their mode comes from their own submit fields.
"""

from __future__ import annotations

import threading
import types

import pytest

from gateway import active_voice
from gateway.session_surface import turn_mode
from tui_gateway import server


class _InlineThread:
    """Run threads synchronously so the test observes the turn's final state."""

    def __init__(self, target=None, daemon=None, args=(), kwargs=None, name=None):
        self._target, self._args, self._kwargs = target, args, kwargs or {}

    def start(self):
        if self._target is not None:
            self._target(*self._args, **self._kwargs)

    def is_alive(self):
        return False

    def join(self, timeout=None):
        return None


def _session(agent=None, **extra):
    return {
        "agent": agent if agent is not None else types.SimpleNamespace(),
        "session_key": "session-key",
        "history": [],
        "history_lock": threading.Lock(),
        "history_version": 0,
        "running": False,
        "attached_images": [],
        "image_counter": 0,
        "cols": 80,
        "slash_worker": None,
        "show_reasoning": False,
        "tool_progress_mode": "all",
        "inflight_turn": None,
        **extra,
    }


class _Recorder:
    """An agent stand-in that records the model-bound message and the mode stamp of each turn."""

    final_response = "ok"

    def __init__(self):
        self.seen: list = []
        self.valid_tool_names = {"read_window_below", "computer_use", "browser_navigate"}
        self._turn_mode_header = ""

    def run_conversation(self, message, **_kwargs):
        self.seen.append((message, self._turn_mode_header))
        return {"final_response": self.final_response, "messages": []}


VOICE_SHAPED_REPLY = "DONE: the two tasks finished\n\n---\nTASK 1: merged; TASK 2: deployed to staging"

BATCH_NOTICE = (
    "[ASYNC DELEGATION BATCH COMPLETE — deleg_1]\n"
    "A background fan-out unit you dispatched earlier — 2 subagent(s) — has finished.\n"
    "--- ✓ TASK 1/2 ---\nmerged the fix\n--- ✓ TASK 2/2 ---\ndeployed to staging"
)


@pytest.fixture(autouse=True)
def _fresh_registry():
    active_voice.reset()
    yield
    active_voice.reset()


@pytest.fixture()
def emits(monkeypatch):
    captured: list = []
    monkeypatch.setattr(server, "_emit", lambda event, sid, payload=None: captured.append((event, sid, payload)))
    return captured


@pytest.fixture()
def turn_env(monkeypatch, tmp_path):
    """Neutralize the turn pipeline's environment-heavy side paths (as test_turn_mode does)."""
    monkeypatch.setattr(server.threading, "Thread", _InlineThread)
    monkeypatch.setattr(server, "_wire_callbacks", lambda sid: None)
    monkeypatch.setattr(server, "_sync_agent_model_with_config", lambda sid, session: None)
    monkeypatch.setattr(server, "_session_cwd", lambda session: str(tmp_path))
    monkeypatch.setattr(server, "_register_session_cwd", lambda session: None)
    monkeypatch.setattr(server, "_tts_stream_begin", lambda: None)
    monkeypatch.setattr(server, "_sync_session_key_after_compress", lambda *a, **k: None)
    monkeypatch.setattr(server, "_get_usage", lambda agent: {})
    monkeypatch.setattr(server, "_hermes_home", tmp_path)


def _delivered(emits) -> str:
    payloads = [payload for event, _sid, payload in emits if event == "message.complete"]
    assert payloads, "the turn must deliver a message.complete"
    return payloads[-1]["text"]


def _notification_turn(session, agent, text=BATCH_NOTICE):
    return server._notif_submit("rid", "sid", session, text, "notification dispatch")


# ── (a) an open mic makes the async completion a spoken turn ──────────────


def test_an_async_completion_is_mode_voice_while_the_mic_is_open(turn_env, emits):
    """The notice arrives as MODE=voice, so Hermes answers with the spoken contract: one headline,
    a bare divider, then the detail card — instead of a markdown block read verbatim."""
    active_voice.open_session("sid", "session-key")
    agent = _Recorder()
    agent.final_response = VOICE_SHAPED_REPLY
    session = _session(agent=agent)

    assert _notification_turn(session, agent) is True

    message, header = agent.seen[-1]
    assert header == "[MODE=voice]"
    # The notice itself rides unchanged (the durable row is the same words).
    assert message.startswith(BATCH_NOTICE) or BATCH_NOTICE in message
    # ...and the per-turn note carries the spoken reply contract, not the HUD/text framing.
    assert "Format it exactly as" in message and "DONE:" in message
    assert "the detail card" in message
    # A voice turn is never rewritten: its own contract owns the shape.
    assert _delivered(emits) == VOICE_SHAPED_REPLY


def test_the_lease_is_found_by_the_session_key_too(turn_env, emits):
    """Routing can address the durable key rather than the UI id; either one is the same session."""
    active_voice.open_session("", "session-key")
    agent = _Recorder()
    session = _session(agent=agent)

    _notification_turn(session, agent)

    assert agent.seen[-1][1] == "[MODE=voice]"


def test_a_notification_for_another_session_stays_text(turn_env, emits):
    """Only the session that holds the microphone is spoken; a sibling tab is untouched."""
    active_voice.open_session("other-sid", "other-key")
    agent = _Recorder()
    agent.final_response = VOICE_SHAPED_REPLY
    session = _session(agent=agent)

    _notification_turn(session, agent)

    assert agent.seen[-1][1] == "[MODE=text]"
    assert "Format it exactly as" not in agent.seen[-1][0]


# ── (b) a closed or expired session reverts to text at once ───────────────


def test_a_closed_voice_session_reverts_the_completion_to_text(turn_env, emits):
    active_voice.open_session("sid", "session-key")
    active_voice.close_session("sid", "session-key")
    agent = _Recorder()
    agent.final_response = VOICE_SHAPED_REPLY
    session = _session(agent=agent)

    _notification_turn(session, agent)

    assert agent.seen[-1][1] == "[MODE=text]"
    assert "Format it exactly as" not in agent.seen[-1][0]
    # The text turn is delivered in plain text: no status word opener, no bare divider.
    text = _delivered(emits)
    assert not text.startswith("DONE:") and "Done." in text
    assert not any(line.strip() == "---" for line in text.splitlines())


def test_an_expired_lease_reverts_the_completion_to_text(turn_env, emits, monkeypatch):
    """The client crashed without closing: the TTL is what brings the session back to text."""
    now = [500.0]
    monkeypatch.setattr(active_voice, "_monotonic", lambda: now[0])
    active_voice.open_session("sid", "session-key", ttl=30)
    now[0] += 31
    agent = _Recorder()
    session = _session(agent=agent)

    _notification_turn(session, agent)

    assert agent.seen[-1][1] == "[MODE=text]"


def test_a_voice_turn_refreshes_the_lease_so_a_slow_completion_is_still_spoken(monkeypatch):
    """Halfway through a call, a voice delegation re-arms the lease: a completion 10 minutes in
    must still be spoken, and only an idle session may lapse."""
    now = [0.0]
    monkeypatch.setattr(active_voice, "_monotonic", lambda: now[0])
    active_voice.open_session("sid", "session-key", ttl=30)
    now[0] += 20
    assert active_voice.touch_session("sid", "session-key") is True  # the voice submit path
    now[0] += 25
    assert active_voice.notification_turn_mode("sid", "session-key") is not None
    now[0] += 6
    assert active_voice.notification_turn_mode("sid", "session-key") is None


# ── (c) typed and non-notification turns keep their own mode ──────────────


def test_a_typed_turn_stays_text_while_the_mic_is_open(turn_env, emits):
    """A typed message is MODE=text from its own submit fields, microphone or not."""
    active_voice.open_session("sid", "session-key")
    agent = _Recorder()
    session = _session(agent=agent)

    assert server._run_prompt_submit("rid", "sid", session, "type this instead", mode=turn_mode()) is True

    message, header = agent.seen[-1]
    assert header == "[MODE=text]"
    assert "Format it exactly as" not in message


def test_other_synthesized_turns_are_not_spoken_while_the_mic_is_open(turn_env, emits):
    """Goal continuations, loop ticks and the queued drain pass no mode: the lease is for
    background completions only, so those stay MODE=text by construction."""
    active_voice.open_session("sid", "session-key")
    agent = _Recorder()
    session = _session(agent=agent)

    assert server._run_prompt_submit("rid", "sid", session, "continue the goal") is True

    assert agent.seen[-1][1] == "[MODE=text]"


def test_an_explicit_mode_is_never_overridden_by_the_lease(turn_env, emits):
    """A caller that already knows its turn's mode wins: the lease only fills in an absent one."""
    active_voice.open_session("sid", "session-key")
    seen: list = []

    def fake_run(rid, sid, session, text, **kwargs):
        seen.append(kwargs.get("mode"))
        return True

    original = server._run_prompt_submit
    server._run_prompt_submit = fake_run
    try:
        server._notif_submit("rid", "sid", _session(), "notice", "dispatch", mode=turn_mode())
    finally:
        server._run_prompt_submit = original

    assert seen == [turn_mode()]
