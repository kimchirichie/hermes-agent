"""``DEFAULT_CONFIG["wake_word"]``: wake-phrase detection settings.

Split out of ``hermes_cli/config_defaults.py`` (its FILE_LINES cap). Pure data, like its
``config_defaults_voice`` sibling; ``DEFAULT_CONFIG`` splats it, so the leaves and their values
are unchanged and ``scripts/ci/check_docs_drift.py`` sees the same keys.
"""

WAKE_WORD_DEFAULTS = {
    "enabled": False,
    "surface": "auto",  # eligible surface: "auto" (first claimant) | "cli" | "tui" | "gui"
    "input_device": None,  # PortAudio input device index/name; null = process default
    "capture": "auto",  # auto | local | client (desktop streams mic via wake.feed)
    # auto: first platform-supported engine (openwakeword, sherpa, porcupine).
    # Explicit choices stay pinned. Porcupine needs PORCUPINE_ACCESS_KEY.
    "provider": "auto",
    # sherpa: this IS the detected phrase; other engines: cosmetic label (detection is keyed by
    # the model/keyword below)
    "phrase": "hey hermes",
    "sensitivity": 0.6,  # 0.0-1.0 threshold, consistent across engines (higher = stricter)
    # openWakeWord/pyopen-wakeword only: consecutive over-threshold frames to fire (higher = fewer
    # false triggers, more latency; 1 = single-frame)
    "confirmation_frames": 3,
    "start_new_session": True,  # fresh session on wake vs. continue the current one (detached-spawn: ok — a config key)
    # sherpa only: listen for every wake-enabled profile's phrase and route to it
    "profile_routing": True,
    "openwakeword": {
        # "hey_hermes" | built-in openWakeWord name ("hey_jarvis", "alexa", ...) | path to a
        # custom .tflite model
        "model": "hey_hermes",
    },
    "sherpa": {
        # sherpa-onnx KWS model dir; empty = auto-download the small English zipformer
        "model_dir": "",
    },
    "porcupine": {
        # built-in keyword ("jarvis", "computer", ...) or path to a custom .ppn
        "keyword": "jarvis",
    },
}
