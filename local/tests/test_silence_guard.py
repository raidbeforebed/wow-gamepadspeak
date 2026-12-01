#!/usr/bin/env python3
"""The silence guard: a near-silent clip must never reach the service or the chat.

Whisper on near-silence does not answer with an empty transcript. Posting two
seconds of room tone to the live service with ``vad`` off returns "Thank you.",
and that text would be typed into guild chat. So the guard runs before the post,
and a clip it rejects leaves nothing to type.

Two levels are checked here:

1. ``gamepadspeak.core.silence`` in isolation, with the post callable observed.
2. The real helper path, ``Coordinator._finish`` -> ``Transcriber`` -> the guard,
   with the injector recorded, which is what actually decides whether a chat
   message is emitted.

The clip-level checks need no service and no audio device. The optional live
check at the end runs only when the transcription service is reachable, and it
proves the guard is what stopped the hallucination by showing the same clip
coming back as "Thank you." when it is posted directly.
"""
import os
import sys
import types
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
HELPER_DIR = str(ROOT / "helper")
sys.path.insert(0, HELPER_DIR)

import numpy as np  # noqa: E402

from gamepadspeak.core import silence  # noqa: E402

failures = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}{(': ' + detail) if detail else ''}")
    if not ok:
        failures.append(name)


SAMPLE_RATE = 16000
POSTED = []


def post_recorder(text="inc two mobs on the left"):
    """A stand-in for the transcription call that records being used."""
    def post():
        POSTED.append(text)
        return text
    return post


def zero(seconds=SAMPLE_RATE * 2):
    return np.zeros(int(seconds), dtype=np.float32)


def room_tone(seconds=2.0, level=0.004, seed=7):
    rng = np.random.default_rng(seed)
    return (rng.standard_normal(int(SAMPLE_RATE * seconds)) * level).astype(np.float32)


def speech_like(seconds=2.0, level=0.06, seed=11):
    """Loud enough to clear the floor: a modulated tone, not real speech."""
    rng = np.random.default_rng(seed)
    t = np.arange(int(SAMPLE_RATE * seconds)) / SAMPLE_RATE
    carrier = np.sin(2 * np.pi * 180 * t) * level
    return (carrier + rng.standard_normal(len(t)) * level * 0.05).astype(np.float32)


print("== a silent clip is rejected and nothing is posted ==")
POSTED.clear()
result = silence.gate({}, zero(), post_recorder(), sample_rate=SAMPLE_RATE)
check("the clip is not accepted", result.accepted is False, str(result.accepted))
check("the verdict is silence", result.reason == "silence", result.reason)
check("the message is the user-facing one", result.message == "That looked like silence",
      repr(result.message))
check("no text is returned for typing", result.text == "", repr(result.text))
check("the post callable was never called", POSTED == [], str(POSTED))
check("detail records that nothing was posted", result.detail.get("posted") is False,
      str(result.detail))

print("\n== room tone under the floor is rejected too ==")
POSTED.clear()
tone = silence.gate({}, room_tone(), post_recorder(), sample_rate=SAMPLE_RATE)
check("room tone at rms 0.004 is rejected", tone.accepted is False, f"rms {tone.rms:.5f}")
check("room tone posts nothing", POSTED == [], str(POSTED))
check("room tone is called silence, not too short", tone.reason == "silence", tone.reason)

print("\n== a clip under 0.25 s is rejected as too short ==")
POSTED.clear()
short = silence.gate({}, zero(int(SAMPLE_RATE * 0.20)), post_recorder(), sample_rate=SAMPLE_RATE)
check("a 0.20 s clip is rejected", short.accepted is False)
check("the reason is too_short", short.reason == "too_short", short.reason)
check("a short clip says so rather than claiming silence",
      short.message == "That clip was too short to be speech", repr(short.message))
check("a short clip posts nothing", POSTED == [], str(POSTED))

print("\n== the boundaries are 0.25 s and min_rms, as the spec says ==")
just_under = silence.gate({}, room_tone(0.249), post_recorder(), sample_rate=SAMPLE_RATE)
check("0.249 s is rejected even when it is loud enough",
      just_under.accepted is False and just_under.reason == "too_short", just_under.reason)
at_floor = silence.gate({}, np.full(SAMPLE_RATE * 2, 0.008, dtype=np.float32),
                        post_recorder(), sample_rate=SAMPLE_RATE)
check("exactly min_rms passes the floor", at_floor.accepted is True, f"rms {at_floor.rms:.5f}")

print("\n== a loud enough clip is posted, once ==")
POSTED.clear()
loud = silence.gate({}, speech_like(), post_recorder("send this"), sample_rate=SAMPLE_RATE)
check("a clip above the floor is accepted", loud.accepted is True, f"rms {loud.rms:.4f}")
check("it is posted exactly once", POSTED == ["send this"], str(POSTED))
check("the transcript is available for typing", loud.text == "send this", repr(loud.text))

print("\n== the configured floor is honoured ==")
loudcfg = {"audio": {"min_rms": 0.2}}
POSTED.clear()
strict = silence.gate(loudcfg, speech_like(level=0.06), post_recorder(), sample_rate=SAMPLE_RATE)
check("a higher configured min_rms rejects a quiet clip", strict.accepted is False,
      f"rms {strict.rms:.4f}")
check("the strict rejection posts nothing", POSTED == [], str(POSTED))
loose = {"audio": {"min_rms": 0.0005}}
check("a lower configured min_rms accepts the same clip",
      silence.gate(loose, room_tone(), post_recorder()).accepted is True)
bad = {"audio": {"min_rms": "loud"}}
check("an unusable min_rms falls back to the default rather than accepting everything",
      silence.gate(bad, zero(), post_recorder()).accepted is False)

print("\n== a WAV on disk is measured the same way ==")
scratch = Path(os.environ.get("TMPDIR") or "/tmp")
wav = scratch / "gps-silence-guard-test.wav"
with wave.open(str(wav), "wb") as handle:
    handle.setnchannels(1)
    handle.setsampwidth(2)
    handle.setframerate(SAMPLE_RATE)
    handle.writeframes((np.clip(room_tone(), -1, 1) * 32767).astype("<i2").tobytes())
POSTED.clear()
from_wav = silence.gate_wav({}, wav, post_recorder(), log=None)
check("a silent WAV file is rejected", from_wav.accepted is False, f"rms {from_wav.rms:.5f}")
check("a silent WAV file posts nothing", POSTED == [], str(POSTED))
check("the WAV verdict message matches", from_wav.message == "That looked like silence")
try:
    wav.unlink()
except OSError:
    pass

# ---------------------------------------------------------------------------
# The real engine path: does a silence clip produce a chat message?
# ---------------------------------------------------------------------------
print("\n== the engine types nothing for a silence clip ==")


class _AnyAttr:
    def __getattr__(self, item):
        return object()


def _stub(name, **attrs):
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    sys.modules[name] = module
    return module


pygame = _stub("pygame")
pygame.version = types.SimpleNamespace(ver="stub")
pygame.get_sdl_version = lambda: (2, 30, 0)
for attr in ("CONTROLLERDEVICEADDED", "CONTROLLERDEVICEREMOVED", "JOYDEVICEADDED",
             "JOYBUTTONDOWN", "CONTROLLERBUTTONDOWN", "CONTROLLERBUTTONUP",
             "CONTROLLERAXISMOTION", "JOYAXISMOTION"):
    setattr(pygame, attr, hash(attr) % 100)
pygame.init = lambda: None
pygame.event = types.SimpleNamespace(get=lambda *a: [], pump=lambda: None)
pygame.joystick = types.SimpleNamespace(Joystick=lambda i: _AnyAttr(), init=lambda: None)
pygame.time = types.SimpleNamespace(wait=lambda *a: None)
_sdl2 = _stub("pygame._sdl2")
_sdl2.controller = types.SimpleNamespace(is_controller=lambda i: False,
                                         Controller=lambda i: _AnyAttr(),
                                         get_count=lambda: 0, init=lambda: None)
pygame._sdl2 = _sdl2
_stub("sounddevice", InputStream=object, query_devices=lambda **k: {}, sleep=lambda *a: None,
      play=lambda *a, **k: None)

sys.path.insert(0, str(ROOT / "helper"))
import gamepadspeak_engine as E  # noqa: E402
import argparse  # noqa: E402

# The engine's human log is noise here; stdout carries the protocol.
E._log_stream = sys.stderr

DELIVERED = []
E.Injector.deliver = lambda self, text, *a, **k: DELIVERED.append(text) or True
E.wow_is_frontmost = lambda: True   # focus is not what this test is about

POSTS = []


class RecordingTranscriber:
    """The real EngineTranscriber with only the transport replaced.

    The gate, the staged WAV and the cleanup are the engine's own code; only
    ``_post`` is faked, because the service is not reachable from every machine
    this suite runs on. A gate that let a silent clip through would show up here as
    a recorded post.
    """

    def __init__(self):
        self.real = E.EngineTranscriber({}, token_file=None, min_rms=0.008)
        # The gate runs inside the real transcribe_checked; only the HTTP hop is faked.
        # Recording on the transcriber, not in a module global, so a run that never
        # reaches the service cannot look like one that did.
        self.real._post = lambda path, service_path: (
            POSTS.append(str(path)) or "Thank you.")
        self.last = None

    def transcribe_checked(self, audio, rate):
        self.last = self.real.transcribe_checked(audio, rate)
        return self.last


def engine_args(**overrides):
    base = dict(
        wow_dir="/tmp/_forever_", button=None, modifiers=None, raw_button=None,
        language="en", stt_url="http://127.0.0.1:9130", stt_token=None,
        stt_stage=None, stt_timeout=5.0, input_device=None, min_rms=None,
        close_command=None, close_delay=0.0, close_type_delay=0.0, close_key="Escape",
        silent=True, open_key="ENTER", max_seconds=60, any_app=True, events=True,
        config=None, heartbeat_interval=5.0, exit_after_ready=0.0, reload_seconds=2.0,
    )
    base.update(overrides)
    return argparse.Namespace(**base)


def finish(clip, rate=SAMPLE_RATE):
    """Run one clip through the engine's own finish path, exactly as a press would."""
    coordinator = E.Coordinator(engine_args())
    coordinator.transcriber = RecordingTranscriber()
    coordinator._finish(clip, rate)
    return coordinator


DELIVERED.clear()
POSTS.clear()
coordinator = finish(room_tone())
check("a silence clip types no chat message", DELIVERED == [], str(DELIVERED))
check("the service was never called for a silence clip", POSTS == [], str(POSTS))
check("the guard recorded the silence message",
      coordinator.transcriber.last is not None
      and coordinator.transcriber.last.message == "That looked like silence",
      repr(getattr(coordinator.transcriber.last, "message", None)))
check("the engine went back to idle after a silence clip",
      coordinator.state == E.Coordinator.IDLE, coordinator.state)

print("\n== a too-short clip types nothing either ==")
DELIVERED.clear()
POSTS.clear()
coordinator = finish(zero(int(SAMPLE_RATE * 0.1)))
check("a 0.1 s clip types no chat message", DELIVERED == [], str(DELIVERED))
check("a 0.1 s clip is never posted", POSTS == [], str(POSTS))
check("the guard calls it too short",
      coordinator.transcriber.last is not None
      and coordinator.transcriber.last.reason == "too_short",
      repr(getattr(coordinator.transcriber.last, "reason", None)))

print("\n== a real clip still reaches the chat ==")
DELIVERED.clear()
POSTS.clear()
coordinator = finish(speech_like())
check("an audible clip is posted exactly once", len(POSTS) == 1, str(POSTS))
check("an audible clip is typed into chat", DELIVERED == ["Thank you."], str(DELIVERED))

print("\n== --min-rms overrides the stored floor ==")
strict = E.Coordinator(engine_args(min_rms=0.5))
check("the flag reaches the guard config",
      strict.config()["audio"]["min_rms"] == 0.5, str(strict.config().get("audio")))
loose = E.Coordinator(engine_args(min_rms=None))
check("with no flag the config decides",
      loose.config()["audio"].get("min_rms") is not None,
      str(loose.config().get("audio")))

print("\n== the guard never raises on odd input ==")
for payload, label in ((np.zeros(0, dtype=np.float32), "empty clip"),
                       ([], "empty list"),
                       (b"", "empty bytes"),
                       (np.zeros((100, 2), dtype=np.float32), "two-channel clip")):
    try:
        outcome = silence.gate({}, payload, post_recorder())
        check(f"{label} is handled without raising", outcome.accepted is False, outcome.reason)
    except Exception as exc:  # noqa: BLE001
        check(f"{label} is handled without raising", False, f"{type(exc).__name__}: {exc}")


print("\n== the live service still hallucinates on the clip the guard stopped ==")
url = os.environ.get("GPS_TEST_STT_URL", "http://127.0.0.1:9130")
live = False
try:
    import json
    import urllib.request
    with urllib.request.urlopen(url.rstrip("/") + "/health", timeout=5) as response:
        live = response.status == 200
except Exception:
    live = False

if live:
    # GPS_TEST_TOKEN is a path to the token file, the same contract the other suites use
    # and the same one gpu_stt.GpuStt takes. A literal token is accepted too, so a caller
    # cannot be tripped up by passing the secret itself.
    token = None
    raw = os.environ.get("GPS_TEST_TOKEN")
    candidates = [Path(raw)] if raw else []
    candidates.append(ROOT / "local" / "trigger.json")
    for candidate in candidates:
        try:
            text = candidate.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if candidate.name == "trigger.json":
            import json as _json
            try:
                text = Path(_json.loads(text)["token_file"]).read_text(encoding="utf-8").strip()
            except Exception:
                continue
        token = text or None
        if token:
            break
    stage_local = Path(os.environ.get("GPS_TEST_STAGE_LOCAL")
                       or Path.home() / "Agent_Fast" / "staging" / "stt-stage")
    stage_service = os.environ.get("GPS_TEST_STAGE_SERVICE") or str(stage_local)
    clip = stage_local / f"gps-guard-{os.getpid()}.wav"
    try:
        stage_local.mkdir(parents=True, exist_ok=True)
        with wave.open(str(clip), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(SAMPLE_RATE)
            handle.writeframes((np.clip(room_tone(), -1, 1) * 32767).astype("<i2").tobytes())
        body = json.dumps({"path": f"{stage_service}/{clip.name}", "vad": False,
                           "beam_size": 1, "language": "en"}).encode()
        request = urllib.request.Request(url.rstrip("/") + "/transcribe", data=body,
                                         method="POST",
                                         headers={"Content-Type": "application/json",
                                                  **({"X-Auth-Token": token} if token else {})})
        with urllib.request.urlopen(request, timeout=60) as response:
            payload = json.loads(response.read().decode())
        unguarded = " ".join((seg.get("text") or "").strip()
                             for seg in payload.get("segments", [])).strip()
        check("the unguarded clip really does come back as a hallucination",
              unguarded != "" and "thank you" in unguarded.lower(), repr(unguarded))
        guarded = silence.gate_wav({}, clip, lambda: unguarded)
        check("the guard stops that same clip", guarded.accepted is False,
              f"{guarded.reason}: rms {guarded.rms:.5f}")
        check("the guard's message is the user-facing one",
              guarded.message == "That looked like silence", repr(guarded.message))
    finally:
        try:
            clip.unlink()
        except OSError:
            pass
else:
    print("[SKIP] the transcription service is not reachable; the clip-level checks above "
          "already prove the post is skipped.")

print()
if failures:
    print(f"FAILED: {len(failures)} -> {failures}")
    sys.exit(1)
print("all silence guard checks passed")
