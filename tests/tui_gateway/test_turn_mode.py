"""A turn's MODE is a property of the TURN, never of the session.

Two labels, set only by the app seam: MODE=voice for a turn that came from a live voice
delegation (the ``voice-live`` surface), MODE=text for every other turn (typed, cron wrapper,
background result, goal continuation, loop tick, queued drain, steered or out-of-band message).
The stamp is the FIRST line of the model input, so the latest turn alone decides the reply
format; nothing carries a format over from an earlier turn.

Before this seam, a voice submit wrote ``client_surface`` / ``voice_live_context`` onto the
SESSION and every synthesized entry (notification, goal continuation, loop tick, queued drain,
compute-host child) read them back, so a typed or background turn was told it was in voice.
These tests pin the per-turn contract and fail if the session's remembered values are read.
"""

from __future__ import annotations

import threading
import types

import pytest

from agent.turn_context import build_api_messages
from gateway.session_surface import TurnMode, turn_mode, turn_mode_from_committed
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


@pytest.fixture()
def emits(monkeypatch):
    captured: list = []
    monkeypatch.setattr(server, "_emit", lambda event, sid, payload=None: captured.append((event, sid, payload)))
    return captured


@pytest.fixture()
def turn_env(monkeypatch, tmp_path):
    """Neutralize the turn pipeline's environment-heavy side paths (as test_auto_continue does)."""
    monkeypatch.setattr(server.threading, "Thread", _InlineThread)
    monkeypatch.setattr(server, "_wire_callbacks", lambda sid: None)
    monkeypatch.setattr(server, "_sync_agent_model_with_config", lambda sid, session: None)
    monkeypatch.setattr(server, "_session_cwd", lambda session: str(tmp_path))
    monkeypatch.setattr(server, "_register_session_cwd", lambda session: None)
    monkeypatch.setattr(server, "_tts_stream_begin", lambda: None)
    monkeypatch.setattr(server, "_sync_session_key_after_compress", lambda *a, **k: None)
    monkeypatch.setattr(server, "_get_usage", lambda agent: {})
    monkeypatch.setattr(server, "_hermes_home", tmp_path)


class _Recorder:
    """An agent stand-in that records the model-bound message and the mode stamp of each turn."""

    def __init__(self):
        self.seen: list = []
        self.valid_tool_names = {"read_window_below", "computer_use", "browser_navigate"}
        self._turn_mode_header = ""

    def run_conversation(self, message, **kwargs):
        self.seen.append((message, self._turn_mode_header))
        return {"final_response": "ok", "messages": []}


def _run_turn(session, text, mode=None):
    return server._run_prompt_submit("rid", "sid", session, text, mode=mode)


# ── The labels ────────────────────────────────────────────────────────────


def test_a_live_voice_delegation_is_voice_and_everything_else_is_text():
    voice = turn_mode("voice-live", "User: check journey 12", True)
    assert voice.mode == "voice" and voice.header == "[MODE=voice]"
    assert voice.voice_context == "User: check journey 12"
    for label in (turn_mode(), turn_mode("hud"), turn_mode("pet-overlay"),
                  turn_mode("", "User: smuggled"), turn_mode_from_committed({}), turn_mode_from_committed(None)):
        assert label.mode == "text" and label.header == "[MODE=text]"
        assert label.voice_context == ""


def test_the_transcript_only_rides_a_live_voice_turn_and_keeps_its_newest_characters():
    """The reviewer's probe: ``[:6000]`` kept the OLDEST text and dropped the newest correction."""
    from gateway.session_surface import admit_surface

    old = "User: " + "a" * 6000
    newest = old + "User: actually Thursday, not Friday"
    mode = turn_mode("voice-live", newest, True)
    assert len(mode.voice_context) == 6000
    assert mode.voice_context.endswith("Thursday, not Friday"), "the newest correction must survive"
    # Off the live surface the transcript is dropped outright.
    assert turn_mode("", newest, True).voice_context == ""
    assert turn_mode("hud", newest, True).voice_context == ""
    # The committed shape the admission validator builds makes the same cut.
    committed = admit_surface({"surface": "voice-live", "voice_context": newest})["surface_v1"]
    assert committed["voice_context"].endswith("Thursday, not Friday")
    assert len(committed["voice_context"]) == 6000


def test_turn_mode_from_committed_reads_the_committed_surface_v1_shape():
    committed = {"surface": "voice-live", "voice_context": "User: hi", "voice_turn": True}
    assert turn_mode_from_committed(committed) == TurnMode(surface="voice-live", voice_context="User: hi",
                                                          voice_turn=True)


# ── The note and the stamp are per turn, not remembered on the session ────


def test_a_synthesized_turn_after_a_voice_submit_carries_no_note_and_no_old_transcript(turn_env, emits):
    """The bug: a background/notification turn reused the session's remembered voice values."""
    agent = _Recorder()
    session = _session(agent=agent)
    # A session left over from a voice turn: the remembered fields a stale session carries.
    session["client_surface"] = "voice-live"
    session["voice_live_context"] = "User: the OLD spoken words"

    assert _run_turn(session, "[Notification] background result ready") is True

    message, header = agent.seen[-1]
    assert "[Note: this message is a delegation from a live spoken conversation" not in message
    assert "OLD spoken words" not in message
    assert header == "[MODE=text]"


def test_a_real_voice_delegation_still_gets_the_note_and_its_transcript(turn_env, emits):
    agent = _Recorder()
    session = _session(agent=agent)
    mode = turn_mode("voice-live", "User: check journey 12", True)
    assert _run_turn(session, "check journey 12", mode=mode) is True

    message, header = agent.seen[-1]
    assert "[Note: this message is a delegation from a live spoken conversation" in message
    assert "User: check journey 12" in message
    assert header == "[MODE=voice]"


def test_a_typed_turn_after_a_voice_turn_is_stamped_text_and_gets_no_note(turn_env, emits):
    agent = _Recorder()
    session = _session(agent=agent)
    _run_turn(session, "check journey 12", mode=turn_mode("voice-live", "User: check journey 12", True))
    _run_turn(session, "now type this instead", mode=turn_mode())

    (voice_message, voice_header), (typed_message, typed_header) = agent.seen[0], agent.seen[1]
    assert voice_header == "[MODE=voice]" and typed_header == "[MODE=text]"
    assert "check journey 12" in voice_message
    assert "[Note: this message is a delegation from a live spoken conversation" not in typed_message
    assert "check journey 12" not in typed_message


def test_a_turn_nothing_armed_still_fails_to_text_not_to_the_previous_mode(turn_env, emits):
    """A missing stamp must fail to TEXT; it must never inherit the mode that ran before it."""
    agent = _Recorder()
    session = _session(agent=agent)
    _run_turn(session, "spoken", mode=turn_mode("voice-live", "User: spoken", True))
    _run_turn(session, "no mode passed at all")  # the synthesized-entry default

    assert agent.seen[-1][1] == "[MODE=text]"


# ── The stamp on the wire: the first line of the model input ──────────────


class _ApiAgent:
    api_mode = "chat_completions"
    provider, model = "custom", "fake"
    ephemeral_system_prompt = None
    _compression_warning = None
    _current_turn_timestamp = 10_000.0

    def __init__(self, header):
        self._turn_mode_header = header

    @staticmethod
    def _copy_reasoning_content_for_api(_source, _target):
        return None

    @staticmethod
    def _should_sanitize_tool_calls():
        return False


def _wire_user_content(agent, history, api_content=None):
    turn = history[-1]
    if api_content is not None:
        turn["api_content"] = api_content
    request, _ = build_api_messages(
        agent, history, current_turn_user_idx=len(history) - 1,
        ext_prefetch_cache="", plugin_user_context="", moa_config=None, active_system_prompt="")
    return next(m for m in request if m["role"] == "user")["content"]


def test_the_mode_stamp_is_the_first_line_of_the_model_input_on_every_turn():
    history = [{"role": "user", "content": "check journey 12"}]
    assert _wire_user_content(_ApiAgent("[MODE=voice]"), history).splitlines()[0] == "[MODE=voice]"
    history = [{"role": "user", "content": "now type this"}]
    assert _wire_user_content(_ApiAgent("[MODE=text]"), history).splitlines()[0] == "[MODE=text]"


def test_a_missing_stamp_still_reaches_the_model_as_text():
    """A turn nothing armed (a synthesized entry, a bare admission) fails to TEXT, never to the
    mode that ran before it: the wire is never left unstamped."""
    history = [{"role": "user", "content": "background result"}]
    assert _wire_user_content(_ApiAgent(""), history).splitlines()[0] == "[MODE=text]"


def test_the_stamp_leads_the_stored_sidecar_and_never_enters_it():
    """The sidecar (and its history replay) carries no mode: only the wire copy is stamped."""
    history = [{"role": "user", "content": "check journey 12"}]
    content = _wire_user_content(_ApiAgent("[MODE=voice]"), history, api_content="check journey 12\n\nMEMORY")
    assert content == "[MODE=voice]\n\ncheck journey 12\n\nMEMORY"
    assert "[MODE=" not in history[-1]["api_content"]


def test_the_stamp_leads_a_multimodal_turn_as_a_text_part():
    parts = [{"type": "text", "text": "what is this?"},
             {"type": "image_url", "image_url": {"url": "https://x/img.png"}}]
    history = [{"role": "user", "content": parts}]
    content = _wire_user_content(_ApiAgent("[MODE=text]"), history)
    assert content[0] == {"type": "text", "text": "[MODE=text]"}
    assert content[1]["type"] == "text" and content[-1]["type"] == "image_url"


# ── Every synthesized entry passes its own mode ──────────────────────────


def test_the_hud_note_is_built_from_the_turn_mode_not_the_session(emits):
    """``_hud_surface_note`` took a session dict and read ``client_surface`` off it."""
    agent = types.SimpleNamespace(valid_tool_names={"read_window_below", "computer_use"})
    # A session left over from a HUD turn: the note must come from THIS turn's mode, not from it.
    _session(agent=agent, client_surface="hud", voice_live_context="User: stale")
    # The note for THIS turn's mode: a synthesized (text) turn gets nothing, whatever the session says.
    assert server._hud_surface_note(turn_mode(), agent) == ""
    # A HUD turn still gets its own note.
    assert "read_window_below" in server._hud_surface_note(turn_mode("hud"), agent)
    # A voice turn gets the voice contract and its own transcript, never the session's old one.
    note = server._hud_surface_note(turn_mode("voice-live", "User: fresh", True), agent)
    assert "User: fresh" in note and "stale" not in note


def test_the_queued_envelope_owns_the_mode_and_the_latest_message_decides(turn_env, emits, monkeypatch):
    """A voice submit queued behind a text turn must drain as MODE=voice, and a typed follow-up
    merged onto a voice envelope must drain as MODE=text: the envelope owns the mode."""
    session = _session()
    envelope = server._enqueue_prompt(session, "check journey 12", None,
                                      mode=turn_mode("voice-live", "User: check journey 12", True))
    assert envelope["mode_v1"] == {"surface": "voice-live", "voice_context": "User: check journey 12",
                                   "voice_turn": True}
    # A typed follow-up merges onto the same envelope; the LATEST message decides the mode.
    server._enqueue_prompt(session, "and tomorrow?", None, mode=turn_mode())
    assert "mode_v1" not in session["queued_prompt"]
    assert session["queued_prompt"]["text"] == "check journey 12\n\nand tomorrow?"
    assert server._queued_mode(session["queued_prompt"]).mode == "text"


def test_a_queued_voice_envelope_drains_with_the_voice_note(turn_env, emits, monkeypatch):
    agent = _Recorder()
    session = _session(agent=agent)
    session["queued_prompt"] = {"text": "check journey 12", "transport": None,
                                "mode_v1": {"surface": "voice-live", "voice_context": "User: check journey 12",
                                            "voice_turn": True}}
    monkeypatch.setattr(server, "_session_uses_compute_host", lambda current: False)
    assert server._drain_queued_prompt("rid", "sid", session) is True
    message, header = agent.seen[-1]
    assert header == "[MODE=voice]"
    assert "User: check journey 12" in message


def test_the_compute_host_frame_carries_this_turns_mode(emits):
    """The isolated child's session never receives a client surface: without ``mode_v1`` a voice
    delegation would lose its note and stamp there."""
    session = _session()
    frame = server._compute_host_turn_frame("rid", "sid", session, "check journey 12",
                                            mode=turn_mode("voice-live", "User: hi", True))
    assert frame["mode_v1"] == {"surface": "voice-live", "voice_context": "User: hi", "voice_turn": True}
    # A synthesized isolated turn carries no mode at all (the child stamps text).
    assert "mode_v1" not in server._compute_host_turn_frame("rid", "sid", session, "background result")


def test_the_compute_host_child_reads_the_frames_own_mode(emits):
    from tui_gateway.compute_host import _frame_turn_mode
    assert _frame_turn_mode({"mode_v1": {"surface": "voice-live", "voice_context": "User: hi"}}).mode == "voice"
    assert _frame_turn_mode({}).mode == "text"
    assert _frame_turn_mode({"mode_v1": None}).mode == "text"


def test_the_synthesized_entries_pass_no_mode(monkeypatch, emits):
    """Every synthesized entry leaves ``mode`` unset, which is MODE=text by construction; this
    test pins the calls so a future edit cannot start threading a session surface through."""
    seen: list = []

    def fake_run(rid, sid, session, text, **kwargs):
        seen.append((text, kwargs.get("mode")))
        return True

    monkeypatch.setattr(server, "_run_prompt_submit", fake_run)
    monkeypatch.setattr(server, "_emit", lambda *a, **k: None)
    session = _session()

    # Goal continuation (prompt_turn._dispatch_followup_turn).
    server._dispatch_followup_turn("rid", "sid", session, "continue the goal", "goal continuation dispatch")
    # Notification submit (session_notifications._notif_submit).
    server._notif_submit("rid", "sid", session, "[Notification] done", "notification dispatch")

    assert seen == [("continue the goal", None), ("[Notification] done", None)]


def test_every_synthesized_entry_point_passes_no_mode(monkeypatch, emits, tmp_path):
    """Each entry that calls ``_run_prompt_submit`` directly: auto-continue (crash resume), the
    heartbeat tick, the loop wakeup, the queued drain and the compute-host child. Each passes
    ``mode`` unset (text) or its own envelope/frame mode, never a session field."""
    seen: list = []

    def fake_run(rid, sid, session, text, **kwargs):
        seen.append((text, kwargs.get("mode")))
        return True

    monkeypatch.setattr(server, "_run_prompt_submit", fake_run)
    monkeypatch.setattr(server, "_emit", lambda *a, **k: None)

    # Crash auto-continue (session_auto_continue:131, via _maybe_schedule_auto_continue).
    from tui_gateway.turn_marker import record_turn_start
    home = tmp_path
    record_turn_start(home, "session-key", "the original ask")
    monkeypatch.setattr(server, "_hermes_home", home)
    monkeypatch.setattr(server, "_start_agent_build", lambda sid, session: None)
    monkeypatch.setattr(server, "_wait_agent", lambda session, rid, timeout=30.0: None)
    monkeypatch.setattr(server, "_load_cfg", dict)
    monkeypatch.setattr(server, "_start_session_work", lambda target, name, session=None: target())
    monkeypatch.setattr(server, "_session_profile_runtime_scope",
                        lambda _s: __import__("contextlib").nullcontext())
    monkeypatch.setattr(server, "_ensure_active_session_slot", lambda _sid, _s: None)
    import gateway.warning_notifications as _wn
    monkeypatch.setattr(_wn, "render_notification", lambda _a, **_k: _a())
    server._maybe_schedule_auto_continue("sid", _session(), "session-key")
    assert seen[-1][1] is None and seen[-1][0].startswith("[System note:")

    # Heartbeat tick (session_notifications:328).
    class _HB:
        class state:
            fire_count = 1
            @staticmethod
            def is_due():
                return True
        def __init__(self, **_k):
            pass
        def is_active(self):
            return True
        def due_prompt(self):
            return "heartbeat prompt"
        def abandon_fire(self):
            pass

    monkeypatch.setitem(__import__("sys").modules, "hermes_cli.heartbeat",
                        types.SimpleNamespace(HeartbeatManager=_HB))
    monkeypatch.setattr(server, "_notif_gateway_owns_heartbeat", lambda _s, _k: False)
    server._maybe_fire_tui_heartbeat_tick("sid", _session(session_key="k"))
    assert seen[-1] == ("heartbeat prompt", None)

    # Loop wakeup (session_notifications:416).
    class _Loop:
        state = types.SimpleNamespace(ticks_fired=2)
        def __init__(self, **_k):
            pass
        def is_due(self):
            return True
        def fire_tick(self):
            return "reconcile the spec"
        def complete_tick(self, _text):
            return {}

    monkeypatch.setitem(__import__("sys").modules, "hermes_cli.loops",
                        types.SimpleNamespace(LoopManager=_Loop, goal_blocks_loop_tick=lambda _k: False))
    monkeypatch.setattr(server, "_loop_route_is_gateway_chat", lambda _st: False)
    server._maybe_fire_tui_loop_tick("sid", _session(session_key="k"))
    assert seen[-1] == ("reconcile the spec", None)

    # Queued drain of a typed envelope (session_auto_continue:531).
    monkeypatch.setattr(server, "_session_uses_compute_host", lambda _s: False)
    drain_session = _session(queued_prompt={"text": "typed follow-up", "transport": None})
    server._drain_queued_prompt("rid", "sid", drain_session)
    assert seen[-1][0] == "typed follow-up" and seen[-1][1].mode == "text"


# ── A MODE=text turn never goes out in the voice format ──────────────────


@pytest.mark.parametrize("reply", [
    "DONE: merged the fix into the branch\n\n---\ncommit abc123, PR #42",
    "FAILED: the deploy rejected the manifest",
    "NOT CONFIRMED: the job finished but nothing was written",
    "Here is the summary\n\n---\nthen the detail card",
])
def test_a_text_turn_answered_in_voice_format_is_rewritten_before_delivery(turn_env, emits, reply):
    """Design Step 1's server-side check: the delivered copy is plain text, the stored row keeps
    the model's words. The mode is THIS turn's, so a text turn never keeps the voice shape."""
    agent = _Recorder()

    def run(message, **_k):
        agent.seen.append((message, agent._turn_mode_header))
        return {"final_response": reply, "messages": []}

    agent.run_conversation = run
    session = _session(agent=agent)

    assert _run_turn(session, "plain typed question", mode=turn_mode()) is True

    delivered = [payload for event, _sid, payload in emits if event == "message.complete"]
    assert delivered, "the turn must deliver a message.complete"
    text = delivered[-1]["text"]
    assert not text.lstrip().upper().startswith(("DONE:", "FAILED:", "NOT CONFIRMED:"))
    assert not any(line.strip() == "---" for line in text.splitlines())
    # The plain rewrite keeps the substance.
    assert "merged the fix" in text or "deploy" in text or "job finished" in text or "summary" in text


def test_a_voice_turn_answered_in_voice_format_is_delivered_unchanged(turn_env, emits):
    """The rewrite is text-only: a MODE=voice turn's own contract owns its shape."""
    reply = "DONE: merged it\n\n---\ncommit abc123"
    agent = _Recorder()
    agent.run_conversation = lambda message, **_k: {"final_response": reply, "messages": []}
    session = _session(agent=agent)

    _run_turn(session, "check the merge", mode=turn_mode("voice-live", "User: check the merge", True))

    text = [p for e, _s, p in emits if e == "message.complete"][-1]["text"]
    assert text == reply


def test_the_gateway_delivery_path_rewrites_a_text_turn_the_same_way():
    """The canonical path (Rick's desktop turns) runs the same check at its own delivery point."""
    import asyncio
    from types import SimpleNamespace

    from gateway.config import Platform
    from gateway.response_filters import enforce_turn_mode_reply
    from gateway.run_turn_persistence import GatewayTurnPersistenceMixin
    from gateway.session_surface import surface_turn_scope, turn_mode

    reply = "DONE: shipped\n\n---\nrow 881100"
    with surface_turn_scope(turn_mode().committed() or {}):
        assert enforce_turn_mode_reply(reply, "text") == "Done. shipped\n\nrow 881100"
    with surface_turn_scope(turn_mode("voice-live", "User: go", True).committed()):
        assert enforce_turn_mode_reply(reply, "voice") == reply

    class _Persistence(GatewayTurnPersistenceMixin):
        async def _clear_restart_failure_count(self, _key):
            return None

        def _silence_allowed_for_source(self, *_a, **_k):
            return True

        async_session_store = SimpleNamespace(clear_resume_pending=None)

    shape = _Persistence()._hmwa_shape_agent_response
    source = SimpleNamespace(platform=Platform.LOCAL, chat_id="local", is_bot=False)
    entry = SimpleNamespace(session_id="s1")

    def shaped(mode):
        with surface_turn_scope(mode.committed() or {}):
            return asyncio.run(shape(
                {"final_response": reply, "messages": []}, source, [], entry, "key", "key", 1, "s1",
                "local", 0.0))

    assert shaped(turn_mode())[0] == "Done. shipped\n\nrow 881100"
    assert shaped(turn_mode("voice-live", "User: go", True))[0] == reply




def test_the_notification_note_is_built_from_the_mode_not_the_session(turn_env, emits):
    """``_hud_surface_note`` used to take the session dict; a notification turn must not pick up
    the remembered voice surface even when one is still on the session."""
    from tui_gateway.session_notifications import _hud_surface_note
    agent = types.SimpleNamespace(valid_tool_names=set())
    session = _session(agent=agent, client_surface="voice-live",
                       voice_live_context="User: STALETRANSCRIPT")
    assert session["client_surface"] == "voice-live"  # the session still remembers it
    assert _hud_surface_note(turn_mode(), agent) == ""
    note = _hud_surface_note(turn_mode("voice-live", "User: new", True), agent)
    assert "STALETRANSCRIPT" not in note and "User: new" in note
