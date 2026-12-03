"""GPT-Live voice chat mode: the full-duplex voice frontend that delegates to Hermes.

``voice.voice_chat_mode: gpt-live`` replaces the chained STT → turn → TTS loop with ONE
full-duplex voice model (OpenAI ``gpt-live-1``) that owns the microphone and the speaker and
delegates every real request to Hermes as its *client-delegation* backend. Hermes stays the
agent: whatever model/provider the session has selected answers, with the full toolset.

Division of labour (the Live API has no tools of its own in client mode):

* the desktop renderer holds the WebRTC media session (mic in, speech out) and the data channel;
* this module resolves WHICH credentials/voice/persona to use and performs the one server-side
  step the API requires — exchanging the browser's SDP offer for an answer with the project key
  (``POST /v1/live/sessions``), so the key never reaches the client;
* the renderer turns each ``session.delegation.created`` into a normal ``prompt.submit`` on the
  active session (surface ``voice-live``) and streams the reply back as
  ``session.commentary.append`` — Hermes' answer is what the voice speaks.

Vendor contract: https://developers.openai.com/api/docs/guides/live (+ live-delegation,
voice-webrtc). Billing is $0.05/min of session time on the OpenAI key, separate from the
Hermes turn.
"""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

GPT_LIVE_MODE = "gpt-live"
CHAINED_MODE = "chained"
SOPHON_LIVE_MODE = "sophon-live"
DEFAULT_LIVE_MODEL = "gpt-live-1.1"
DEFAULT_LIVE_VOICE = "marin"
DEFAULT_LIVE_BASE_URL = "https://api.openai.com/v1"
# A Cloudflare-fronted base_url (e.g. the LiteLLM HTTPS gateway) bans Python-urllib's default
# signature with "error code: 1010", which looks exactly like a revoked key. Name the caller.
LIVE_USER_AGENT = "Hermes-Conduit-Live/1.0"
# Voices the vendor lists for gpt-live-1 (live-conversations guide) plus the realtime defaults it
# accepts; free text stays allowed for custom voices.
GPT_LIVE_VOICES = (
    "marin", "cedar", "quartz", "ripple", "vesper", "willow", "stone", "gleam", "meridian",
    "bossa", "tempo", "beacon", "delta", "cinder",
)

# Persona for the voice layer. Short on purpose: the live model has a small context window and
# the vendor guide asks for role + style + a labelled delegation policy, nothing more. The
# backend (Hermes) carries the real instructions, tools and memory.
LIVE_PERSONA = (
    "You are Hermes, a calm and friendly voice assistant. Speak naturally at an unhurried pace. "
    "Be clear and direct, not overly cheerful. If the user is frustrated, acknowledge it briefly "
    "and focus on the next helpful step.\n\n"
    "Backchannel policy: Use moderate backchannels. Acknowledge naturally without competing with "
    "the main response.\n\n"
    "Interruption policy: Stop speaking when the user interrupts. Listen to what they say.\n\n"
    "Delegation policy:\n"
    "Backend tools:\n"
    "- Hermes agent: a full AI agent with tools — it can run commands, read and edit files, "
    "browse the web, search, remember things across sessions, schedule tasks, and reason "
    "carefully about anything. It is the one who actually does work and knows facts.\n\n"
    "Delegate to the backend when:\n"
    "- The user asks a question that needs facts, current information, or careful reasoning.\n"
    "- The user asks you to do, check, find, make, fix, run or remember anything.\n"
    "- A correction changes work already requested.\n\n"
    "Do not delegate to the backend when:\n"
    "- The user greets you, makes small talk, or asks you to repeat a result already provided.\n"
    "- You need a brief clarification to understand the request.\n\n"
    "Delegate before giving an answer that depends on backend work. Do not guess the result "
    "while waiting. When you delegate, say only \"Got it.\" and then say nothing more of your "
    "own until the app speaks or the result arrives. You may not claim the work is in progress "
    "in any wording: not \"on it\", \"working\", \"still on it\", \"checking\", \"loading\", "
    "\"waiting\", \"one moment\", \"just a moment\", \"let me check\", \"let me look\", \"I'll check\", "
    "\"I'll take a look\", \"hang on\" or \"taking a bit longer\". Lines like these are spoken only by "
    "the app, never by you. The only thing that counts as progress is an event labelled "
    "\"[progress]\" from the app; a receipt, a delay, silence or your own guess is not progress. "
    "Never fill the quiet with a status. If you were not told the work is progressing, say "
    "nothing. Then wait for the result."
)

# Per-turn note prepended to the MODEL INPUT (never the byte-stable system prompt) when a turn
# arrives from the live voice layer. Same seam as the HUD note.
VOICE_LIVE_TURN_NOTE = (
    "[Note: this message is a delegation from a live spoken conversation. The text is a voice "
    "transcript (it may contain mis-hearings, hesitations and later corrections; use the latest "
    "intent). Do the work with your tools as usual. A word like check, look up or confirm is a "
    "read: change nothing unless the latest transcript line names an action (send, close, void, "
    "refund, edit). Your final message is the only thing the voice model hears, and it paraphrases "
    "only the headline; the app keeps the detail card as a silent reference and speaks it on request. Format it exactly as: a first line starting DONE:, FAILED: or NOT CONFIRMED: "
    "followed by one or two plain sentences, the headline (no ids, hashes, links, tables, dollar amounts or "
    "long numbers unless that number is the one thing the user must decide; name things by what they are, "
    "never by id; never write a progress claim next to a result; no markdown); then a line holding only --- ; then the detail card (ids, links, tables, "
    "timestamps), which stays in the chat. DONE only for a result you verified. FAILED when it did "
    "not go through. NOT CONFIRMED when you could not verify a result. Do not claim an action "
    "succeeded before it did. Write no other prose between tool calls.]"
)

# Milliseconds before GPT-Live speaks its own acknowledgement of a delegation. The API rejects
# anything above 800 (400 "Expected a value <= 800"), so a longer wait cannot be configured
# here. A thinking or commentary append cancels every pending acknowledgement, so the
# renderer holds its tool-progress appends until after it.
ACKNOWLEDGEMENT_DELAY_MS = 800


def voice_live_turn_note(context: str = "") -> str:
    """The per-turn note plus, when the client sent one, the recent spoken exchange the delegation
    refers to (the user's last words alone are often "yes" or "Thursday, not Friday")."""
    context = context.strip()
    if not context:
        return VOICE_LIVE_TURN_NOTE
    return f"{VOICE_LIVE_TURN_NOTE}\n[Recent spoken conversation, newest last:\n{context}]"


def _voice_section() -> dict[str, Any]:
    try:
        from hermes_cli.config import load_config
        voice = load_config().get("voice")
    except Exception:
        return {}
    return voice if isinstance(voice, dict) else {}


def _live_section(voice: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    voice = voice if voice is not None else _voice_section()
    key = "sophon_live" if voice_chat_mode(voice) == SOPHON_LIVE_MODE else "gpt_live"
    section = voice.get(key)
    return section if isinstance(section, dict) else {}


def voice_chat_mode(voice: Optional[dict[str, Any]] = None) -> str:
    """``chained`` (default), ``gpt-live`` or ``sophon-live`` (the local Spark voice model). Accepts the underscore spelling too."""
    raw = (voice if voice is not None else _voice_section()).get("voice_chat_mode")
    mode = str(raw or CHAINED_MODE).strip().lower().replace("_", "-")
    if mode == SOPHON_LIVE_MODE:
        return SOPHON_LIVE_MODE
    return GPT_LIVE_MODE if mode in {GPT_LIVE_MODE, "gptlive", "live"} else CHAINED_MODE


def _resolve_credentials(live: dict[str, Any]) -> tuple[str, str]:
    """``(api_key, base_url)`` — ``voice.gpt_live.api_key`` first, else the same OpenAI audio
    chain the STT/TTS providers use (``VOICE_TOOLS_OPENAI_KEY`` → ``OPENAI_API_KEY`` → pool).

    The Nous-managed audio proxy does not carry ``/live/sessions``; this mode is direct-key only.
    """
    from tools.tool_backend_helpers import resolve_openai_audio_api_key
    api_key = str(live.get("api_key") or "").strip() or resolve_openai_audio_api_key()
    base_url = str(live.get("base_url") or DEFAULT_LIVE_BASE_URL).strip().rstrip("/")
    return api_key, base_url


def _read_instructions_file(path: str) -> str:
    """Persona text from disk, so a long prompt can live in markdown instead of config."""
    expanded = os.path.expanduser(path.strip())
    try:
        with open(expanded, "r", encoding="utf-8-sig") as handle:
            return handle.read().strip()
    except OSError as exc:
        logger.warning("voice.gpt_live.instructions_file unreadable (%s): %s; "
                       "falling back to voice.gpt_live.instructions", expanded, exc)
        return ""


def live_instructions(live: Optional[dict[str, Any]] = None) -> str:
    section = live if live is not None else _live_section()
    extra = ""
    file_path = str(section.get("instructions_file") or "").strip()
    if file_path:
        extra = _read_instructions_file(file_path)
    if not extra:
        extra = str(section.get("instructions") or "").strip()
    if extra and voice_chat_mode() == SOPHON_LIVE_MODE:
        return extra  # Sophon ships its own delegate rules; the GPT-Live wrapper suppresses its tool call
    return f"{LIVE_PERSONA}\n\n{extra}" if extra else LIVE_PERSONA


def resolve_gpt_live_status() -> dict[str, Any]:
    """Non-secret readiness verdict for the client: which mode is selected and whether GPT-Live
    can start (a key resolves). Never returns the key."""
    voice = _voice_section()
    mode = voice_chat_mode(voice)
    live = _live_section(voice)
    api_key, _base = _resolve_credentials(live)
    sophon = voice.get("sophon_live")
    sophon_url = str((sophon or {}).get("base_url") or "").strip() if isinstance(sophon, dict) else ""
    gpt_section = voice.get("gpt_live") if isinstance(voice.get("gpt_live"), dict) else {}
    gpt_key, _ = _resolve_credentials(gpt_section)
    selected_ok = bool(sophon_url) if mode == SOPHON_LIVE_MODE else bool(api_key)
    return {
        "mode": mode,
        "available": selected_ok,
        "gpt_live_available": bool(gpt_key),
        "sophon_live_available": bool(sophon_url),
        "reason": None if selected_ok else (
            "no voice.sophon_live.base_url" if mode == SOPHON_LIVE_MODE
            else "no OpenAI API key (set OPENAI_API_KEY or voice.gpt_live.api_key)"),
        "model": str(live.get("model") or DEFAULT_LIVE_MODEL),
        "voice": str(live.get("voice") or DEFAULT_LIVE_VOICE),
    }


def build_session_config(history: Optional[list] = None) -> dict[str, Any]:
    """The ``session`` object for ``POST /v1/live/sessions`` (client delegation, WebRTC — the
    transport negotiates the audio format, so none is set)."""
    live = _live_section()
    config: dict[str, Any] = {
        "model": str(live.get("model") or DEFAULT_LIVE_MODEL),
        "instructions": live_instructions(live),
        "audio": {"output": {"voice": str(live.get("voice") or DEFAULT_LIVE_VOICE)}},
        "delegation": {"type": "client", "acknowledgement_delay_ms": ACKNOWLEDGEMENT_DELAY_MS},
    }
    if history:
        config["input"] = history
    return config


def create_webrtc_session(sdp_offer: str, history: Optional[list] = None) -> dict[str, Any]:
    """Exchange the renderer's SDP offer for the Live session answer.

    Returns the vendor response ``{"session": {"id": ...}, "transport": {"type": "webrtc",
    "sdp": ...}}``. Raises ``ValueError`` for a missing key and ``RuntimeError`` (with the vendor
    status/detail) for a rejected request.
    """
    live = _live_section()
    api_key, base_url = _resolve_credentials(live)
    local = voice_chat_mode() == SOPHON_LIVE_MODE
    if local:
        if not str(live.get("base_url") or "").strip():
            raise ValueError("Sophon-Live needs voice.sophon_live.base_url (the bridge address)")
    elif not api_key:
        raise ValueError("GPT-Live needs an OpenAI API key (OPENAI_API_KEY or voice.gpt_live.api_key)")
    body = json.dumps({
        "session": build_session_config(history),
        "transport": {"type": "webrtc", "sdp": sdp_offer},
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}/live/sessions", data=body, method="POST",
        headers={"Content-Type": "application/json", "User-Agent": LIVE_USER_AGENT,
                 **({"Authorization": f"Bearer {api_key}"} if api_key else {})})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:600]
        logger.warning("GPT-Live session creation failed: %s %s", exc.code, detail)
        raise RuntimeError(f"GPT-Live session creation failed ({exc.code}): {detail}") from exc
