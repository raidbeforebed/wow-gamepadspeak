#!/usr/bin/env python3
"""The engine's transcription path: the gate's placement, dispatch, and chat-safe text.

The engine posts clips to the Whisper service. That is the only backend now, because the
in-process model belonged to the upstream helper and went with it. What this suite pins:

* a clip the gate rejects is never posted, at either level (too short, too quiet), and
  the caller is told "looked like silence" rather than being handed an empty transcript;
* an unreachable service raises ``SpeechError`` instead of coming back empty, because an
  empty transcript is indistinguishable from silence and would be reported as such;
* the text handed to the keyboard is ASCII, clipped at the chat limit, and free of the
  recording tail;
* the ``--wow-dir`` default still honours ``$WOW_DIR``.

No desktop is involved: pygame and sounddevice are stubbed, as in the other engine
suites. The optional live section at the end runs only when ``GPS_TEST_STT_URL`` answers.
"""
import os
import sys
import tempfile
import types
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "helper"))

failures = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}{(': ' + detail) if detail else ''}")
    if not ok:
        failures.append(name)


def _stub(name, **attrs):
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    sys.modules[name] = module
    return module


class _AnyAttr:
    def __getattr__(self, item):
        return object()


class _InputStream:
    def __init__(self, *a, **k):
        pass

    def start(self):
        pass

    def stop(self):
        pass

    def close(self):
        pass


pygame = _stub("pygame")
pygame.version = types.SimpleNamespace(ver="2.5.0-stub")
pygame.get_sdl_version = lambda: (2, 30, 0)
for attribute in ("CONTROLLERDEVICEADDED", "CONTROLLERDEVICEREMOVED", "JOYDEVICEADDED",
                   "JOYBUTTONDOWN", "CONTROLLERBUTTONDOWN", "CONTROLLERBUTTONUP",
                   "CONTROLLERAXISMOTION", "JOYAXISMOTION"):
    setattr(pygame, attribute, hash(attribute) % 100)
pygame.init = lambda: None
pygame.event = types.SimpleNamespace(get=lambda *a: [], pump=lambda: None)
pygame.joystick = types.SimpleNamespace(Joystick=lambda i: _AnyAttr(), init=lambda: None)
pygame.time = types.SimpleNamespace(wait=lambda *a: None)
_sdl2 = _stub("pygame._sdl2")
_sdl2.controller = types.SimpleNamespace(is_controller=lambda i: False,
                                         Controller=lambda i: _AnyAttr(),
                                         get_count=lambda: 0, init=lambda: None)
pygame._sdl2 = _sdl2
_stub("sounddevice", InputStream=_InputStream,
      query_devices=lambda **k: {"name": "stub mic"}, sleep=lambda *a: None,
      play=lambda *a, **k: None, default=types.SimpleNamespace(device=(0, 0)))

import numpy as np  # noqa: E402

import gamepadspeak_engine as E  # noqa: E402
from gamepadspeak.core import silence, speech  # noqa: E402

SAMPLE_RATE = 16000

print("== the engine imports with the desktop libraries stubbed ==")
check("the engine has a transcriber", hasattr(E, "EngineTranscriber"))
check("the engine has no in-process model dependency",
      "faster_whisper" not in Path(E.__file__).read_text(),
      "the upstream in-process path went with the rewrite")


def silence_clip(seconds=2.0):
    return np.zeros(int(SAMPLE_RATE * seconds), dtype=np.float32)


def room_tone(seconds=2.0, level=0.004, seed=7):
    rng = np.random.default_rng(seed)
    return (rng.standard_normal(int(SAMPLE_RATE * seconds)) * level).astype(np.float32)


def speech_like(seconds=2.0, level=0.06, seed=11):
    """Loud enough to clear the floor: a modulated tone, not real speech."""
    rng = np.random.default_rng(seed)
    t = np.arange(int(SAMPLE_RATE * seconds)) / SAMPLE_RATE
    carrier = np.sin(2 * np.pi * 180 * t) * level
    return (carrier + rng.standard_normal(len(t)) * level * 0.05).astype(np.float32)


stage = Path(tempfile.mkdtemp(prefix="gps-stage-"))
CALLS = []
# The class's real _post is kept, not overwritten: the transport section below needs it,
# and a test that cannot restore what it replaced proves less than it claims.
REAL_POST = E.EngineTranscriber._post
E.EngineTranscriber._post = lambda self, path, service_path: (
    CALLS.append((str(path), service_path)) or "sent text")

print("\n== a clip the gate rejects is never posted ==")
transcriber = E.EngineTranscriber({"speech": {"language": "en"}}, stage_dir=str(stage),
                                  token_file=None, min_rms=0.008)
CALLS.clear()
quiet = transcriber.transcribe_checked(room_tone(), SAMPLE_RATE)
check("room tone is rejected", quiet.accepted is False, quiet.reason)
check("room tone posts nothing", CALLS == [], str(CALLS))
check("the rejection is the user-facing sentence",
      quiet.message == "That looked like silence", repr(quiet.message))
check("the gate detail records that nothing was posted",
      quiet.detail.get("posted") is False, str(quiet.detail))

short_clip = transcriber.transcribe_checked(silence_clip(0.1), SAMPLE_RATE)
check("a 0.1 s clip is rejected as too short", short_clip.accepted is False
      and short_clip.reason == "too_short", f"{short_clip.reason} {CALLS}")
check("a too-short clip posts nothing", CALLS == [], str(CALLS))

print("\n== an audible clip is posted exactly once and cleaned up ==")
CALLS.clear()
accepted = transcriber.transcribe_checked(speech_like(), SAMPLE_RATE)
check("an audible clip is accepted", accepted.accepted is True, accepted.reason)
check("an audible clip is posted exactly once", len(CALLS) == 1, str(CALLS))
check("the transcript comes back for typing", accepted.text == "sent text",
      repr(accepted.text))
check("the staged clip is removed after the post",
      not list(stage.glob("gps-*.wav")), str(list(stage.glob("gps-*.wav"))))
if CALLS:
    staged, service_path = CALLS[0]
    check("the service is told the staged path it can read",
          service_path == staged and service_path.endswith(".wav"), service_path)

print("\n== the token is optional and never invented ==")
token_file = stage / "token.txt"
token_file.write_text("  secret-token  \n", encoding="utf-8")
with_token = E.EngineTranscriber({}, stage_dir=str(stage), token_file=str(token_file))
check("a token file is read and trimmed", with_token._token() == "secret-token",
      repr(with_token._token()))
check("a missing token file is None, not an exception",
      E.EngineTranscriber({}, token_file="/nonexistent/token")._token() is None)

print("\n== a service failure raises, so nothing empty is mistaken for silence ==")
import urllib.error  # noqa: E402
import urllib.request  # noqa: E402

# The real _post, restored for this section: the refusal has to come from the transport,
# not from a fake, or the test would only prove that the fake was called.
E.EngineTranscriber._post = REAL_POST
saved = urllib.request.urlopen


def refuse(*_args, **_kwargs):
    raise urllib.error.URLError("connection refused")


urllib.request.urlopen = refuse
try:
    broken = E.EngineTranscriber({}, stage_dir=str(stage), url="http://127.0.0.1:9")
    try:
        broken.transcribe_checked(speech_like(), SAMPLE_RATE)
        check("an unreachable service raises SpeechError", False, "no exception")
    except speech.SpeechError as exc:
        check("an unreachable service raises SpeechError", "cannot reach" in str(exc),
              str(exc)[:80])
    check("a failed post leaves no staged clip behind",
          not list(stage.glob("gps-*.wav")), str(list(stage.glob("gps-*.wav"))))
finally:
    urllib.request.urlopen = saved
    E.EngineTranscriber._post = lambda self, path, service_path: (
        CALLS.append((str(path), service_path)) or "sent text")

print("\n== the text handed to the keyboard ==")
check("smart quotes are folded", E.tidy("it\u2019s \u201cfine\u201d") == "it's \"fine\"")
check("a lone recording slash is dropped", E.tidy("working now/") == "working now")
check("a long transcript is clipped", len(E.clip_for_chat(" ".join(["word"] * 100)))
      <= E.CHAT_LIMIT)

print("\n== the --wow-dir default honours $WOW_DIR ==")
saved_wow = os.environ.get("WOW_DIR")
os.environ["WOW_DIR"] = "/tmp/fake_forever_"
try:
    parsed = E.build_parser().parse_args(["--events"])
    check("WOW_DIR overrides the built-in default", parsed.wow_dir == "/tmp/fake_forever_",
          parsed.wow_dir)
finally:
    if saved_wow is None:
        os.environ.pop("WOW_DIR", None)
    else:
        os.environ["WOW_DIR"] = saved_wow

print("\n== the parser accepts exactly the flags the UI builds ==")
from gamepadspeak.core import launch  # noqa: E402

argv = launch.helper_argv({
    "game_dir": "/tmp/_forever_",
    "speech": {"url": "http://127.0.0.1:9130", "token_file": "/tmp/token",
               "stage_dir": "/tmp/stage", "language": "en"},
    "trigger": {"raw_button": 6},
    "modifier": {"sdl_axis": "TRIGGER_RIGHT"},
    "audio": {"device": "Rode NT-USB", "min_rms": 0.012},
})
parsed = E.build_parser().parse_args(argv + ["--events"])
check("every flag the UI builds is accepted by the engine",
      parsed.raw_button == 6 and parsed.min_rms == 0.012
      and parsed.stt_url == "http://127.0.0.1:9130", str(argv))
check("the modifier arrives as the config spelled it",
      parsed.modifiers == "TRIGGER_RIGHT", str(parsed.modifiers))
check("the engine maps TRIGGER_RIGHT to the SDL axis it compares",
      E.parse_axis_name(parsed.modifiers) == "TRIGGERRIGHT", str(parsed.modifiers))

print("\n== a WAV on disk is measured the same way ==")
scratch = Path(os.environ.get("TMPDIR") or tempfile.gettempdir())
wav = scratch / f"gps-gate-{os.getpid()}.wav"
with wave.open(str(wav), "wb") as handle:
    handle.setnchannels(1)
    handle.setsampwidth(2)
    handle.setframerate(SAMPLE_RATE)
    handle.writeframes((np.clip(room_tone(), -1, 1) * 32767).astype("<i2").tobytes())
POSTED = []
from_wav = silence.gate_wav({}, wav, lambda: POSTED.append("posted") or "text", log=None)
check("a silent WAV is rejected", from_wav.accepted is False, f"rms {from_wav.rms:.5f}")
check("a silent WAV posts nothing", POSTED == [], str(POSTED))
try:
    wav.unlink()
except OSError:
    pass

print("\n== the guard never raises on odd input ==")
for payload, label in ((np.zeros(0, dtype=np.float32), "an empty clip"),
                       ([], "an empty list"),
                       (b"", "empty bytes"),
                       (np.zeros((100, 2), dtype=np.float32), "a two-channel clip")):
    try:
        outcome = silence.gate({}, payload, lambda: "text")
        check(f"{label} is handled without raising", outcome.accepted is False,
              outcome.reason)
    except Exception as exc:  # noqa: BLE001
        check(f"{label} is handled without raising", False, f"{type(exc).__name__}: {exc}")

print()
if failures:
    print(f"FAILED: {len(failures)} -> {failures}")
    sys.exit(1)
print("all checks passed")
