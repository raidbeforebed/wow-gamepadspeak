#!/usr/bin/env python3
"""GamepadSpeak engine: a controller press becomes typed speech in the game's chat.

One process. It watches one game controller through SDL, records the microphone while
the trigger is held, posts the clip to the local Whisper service, and types the result
into the game's chat box with ``xdotool``. There is no in-game component: the chat box
is opened with the client's own Enter binding and closed with Escape.

Invariants this module protects:

* **Events are the only machine interface.** With ``--events`` every state change is one
  JSON line on stdout, in the order it happened, and every line is whole and flushed.
  The human log then moves to stderr so a reader of stdout can never be fed a log line.
* **The silence gate runs before the post.** A clip that is too short or too quiet never
  leaves the machine, because Whisper on room tone answers "Thank you." and that would
  be typed into guild chat.
* **One request, one id.** Every recording carries a request id through recording,
  transcribing, inserting and sent. A cancel names the id it drops, and a transcript
  that arrives after that cancel is discarded rather than typed.
* **Nothing here needs the addon.** The addon was upstream code and is deleted; a config
  that still carries its settings is read, and its keys are ignored, never resurrected.
  Do not reintroduce a component in the game folder to close the chat box. A stale copy
  of one is invisible: it loads happily, lacks whatever the newer engine expects, and
  presents as a broken feature in this process. That is why the chat box is opened and
  closed with the client's own keys, and why a GamepadSpeak directory left behind by an
  old install must never be read, repaired or depended on.

The wire format is ``gamepadspeak/core/protocol.py``; the supervisor that spawns this
process is ``gamepadspeak/core/supervisor.py``. Neither is reimplemented here.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# --- the desktop libraries, imported guarded -------------------------------
#
# Two things can go wrong at import, and both used to surface as a bare traceback on a
# stream the supervisor reads as "no events", which it reports as a stalled engine.
#
# 1. A leaked ``PYTHONPATH`` puts a second interpreter's site-packages ahead of this
#    process's own, and that numpy then fails to import its C extension
#    ("_multiarray_umath is not built"). It reads as a broken install and cost a day of
#    chasing the engine. The handler below names the shadowing directory instead.
# 2. pygame, numpy and sounddevice are not stdlib. On a machine without them the honest
#    answer is one fatal protocol error naming what to install, not a restart loop.
IMPORT_FAILURE: BaseException | None = None
try:
    import numpy as np
    import pygame
    import sounddevice as sd
    from pygame._sdl2 import controller as sdl_controller
except ImportError as exc:  # reported by main() through the protocol
    IMPORT_FAILURE = exc
    np = None  # type: ignore[assignment]


def _require_imports() -> None:
    """Raise the recorded import failure, or return when every library loaded."""
    if IMPORT_FAILURE is not None:
        raise IMPORT_FAILURE


from gamepadspeak.core import protocol as wire  # noqa: E402
from gamepadspeak.core import silence, speech  # noqa: E402
import desktop_x11 as desktop  # noqa: E402
from gamepadspeak.core.controller import GestureCapture  # noqa: E402
from gamepadspeak.core.speech import SpeechError  # noqa: E402

SAMPLE_RATE = 16_000

# Trigger axis pressed past this is "held", the same rule the game uses. Below it the
# axis reads as released, so a stick resting at 300 does not count as a modifier.
TRIGGER_AXIS_THRESHOLD = 16_000

# A chat message is capped at 255 characters by the client and anything longer is
# silently dropped on send, which looks exactly like the engine having failed.
CHAT_LIMIT = 240

# How long a send waits before Escape. The box takes a frame or two to consume the
# Enter that sent the line; Escape typed into a half-drained box is swallowed.
CLOSE_DELAY = 0.15

# Per-character delay and the frame gap for Enter now live in helper/desktop_x11.py,
# with the two calls that need them: it is the only module that knows about X11, and
# splitting those timings from the calls they belong to is how they get re-tuned wrongly.
CHAR_DELAY = desktop.CHAR_DELAY
ENTER_HOLD = desktop.ENTER_HOLD

# SDL game-controller constants, spelled out because pygame builds vary in which names
# they export and an AttributeError at start-up is not a useful message.
SDL_BUTTONS = {
    "A": 0, "B": 1, "X": 2, "Y": 3, "BACK": 4, "GUIDE": 5, "START": 6,
    "LEFTSTICK": 7, "RIGHTSTICK": 8, "LEFTSHOULDER": 9, "RIGHTSHOULDER": 10,
    "DPAD_UP": 11, "DPAD_DOWN": 12, "DPAD_LEFT": 13, "DPAD_RIGHT": 14,
    "MISC1": 15, "PADDLE1": 16, "PADDLE2": 17, "PADDLE3": 18, "PADDLE4": 19,
    "TOUCHPAD": 20,
}
SDL_AXES = {"LEFTX": 0, "LEFTY": 1, "RIGHTX": 2, "RIGHTY": 3,
            "TRIGGERLEFT": 4, "TRIGGERRIGHT": 5}
_BUTTON_NAMES = {value: name for name, value in SDL_BUTTONS.items()}
_AXIS_NAMES = {value: name for name, value in SDL_AXES.items()}

# The one namespace a button is named in, after revision 2. The config stores SDL names
# (``trigger.sdl_button``, ``modifier.sdl_axis``) and this engine compares SDL indices,
# so a PAD* name from an older config never silently becomes a different button: it is
# rejected, loudly, and the fix is to capture the gesture again.
_SDL_ONLY = ("The trigger is stored as an SDL name; capture it again on the Pad screen.")

# Characters the X keymap cannot type, or that the client renders as a box. Each one is
# folded to ASCII BEFORE typing, because xdotool types what the keysym table holds and
# a smart quote is not in it.
_ASCII_FOLD = {
    "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
    "\u2013": "-", "\u2014": "-", "\u2026": "...", "\u00a0": " ",
}

_WS = re.compile(r"\s+")
_SPACE_BEFORE_PUNCT = re.compile(r"\s+([,.!?;:])")


# ---------------------------------------------------------------------------
# Human log
# ---------------------------------------------------------------------------
#
# The human log has always been "text on stdout, or through the emitter once --events
# is on". Keep the stream in a module global so --check, which runs before any emitter
# exists, still prints where it always printed.
_log_stream = sys.stdout

# Set by main() only when --events was given. While it is None every emit is a no-op,
# so an install that never passes the flag behaves exactly as it did before the protocol
# existed.
EMITTER: wire.Emitter | None = None

# Test hook: exit this many seconds after ready, so the supervisor's restart budget can
# be exercised against the real engine rather than against the stub.
EXIT_AFTER_READY = 0.0


def log(text: str) -> None:
    """One human line, mirrored through the emitter when the protocol is on."""
    if EMITTER is not None:
        EMITTER.log(text)
        return
    print(f"[{time.strftime('%H:%M:%S')}] {text}", file=_log_stream, flush=True)


def _diagnose_numpy_shadowing(exc: BaseException) -> str | None:
    """Name the directory a shadowing numpy was imported from, when there is one.

    Returns None when the failure is not a shadowing one, so the caller keeps the
    generic advice. A leaked ``PYTHONPATH`` (this box leaks a 3.14 site-packages into
    3.13 sessions) produces exactly this failure, and its message alone points at the
    engine, which is the wrong place to look.
    """
    # numpy may be None here: the guard above records the failure and leaves the name
    # unbound, and a diagnostic that raises while explaining a failure is worse than none.
    location = getattr(np, "__file__", None) if np is not None else None
    if not location:
        return None
    here = str(Path(sys.executable).resolve().parent)
    try:
        foreign = not str(Path(location).resolve()).startswith(here)
    except OSError:
        foreign = True
    if not foreign:
        return None
    return (f"numpy was imported from {location}, which is not the interpreter running "
            f"this engine ({sys.executable}). A PYTHONPATH is shadowing it; run with "
            f"'env -u PYTHONPATH {Path(sys.executable).name} ...' or clear the variable.")


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def config_revision(cfg: dict | None) -> int:
    """A stable number identifying which configuration a running event describes.

    The schema has no revision field and nobody should have to remember to bump one, so
    this is derived: a SHA-256 of the normalised configuration. The same file always
    gives the same number and a changed file always gives a different one, which is what
    lets the page say "this engine is running the settings you just saved".
    """
    if not isinstance(cfg, dict):
        return 0
    try:
        blob = json.dumps(cfg, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    except (TypeError, ValueError):
        return 0
    return int.from_bytes(hashlib.sha256(blob.encode("utf-8")).digest()[:4], "big")


def default_wow_dir() -> Path:
    system = platform.system()
    if system == "Darwin":
        return Path("/Applications/World of Warcraft/_forever_")
    if system == "Windows":
        for base in (os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                     os.environ.get("ProgramFiles", r"C:\Program Files")):
            candidate = Path(base) / "World of Warcraft" / "_forever_"
            if candidate.exists():
                return candidate
        return Path(r"C:\Program Files (x86)\World of Warcraft\_forever_")
    return (Path.home() / "Games" / "world-of-warcraft" / "drive_c" / "Program Files "
            "(x86)" / "World of Warcraft" / "_forever_")


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------

def tidy(text: str) -> str:
    """Fold what a keymap cannot type to ASCII, and drop recording noise.

    Three separate repairs, each of which was a bug on its own:

    * Smart quotes, en and em dashes and ellipses come back from Whisper on real speech.
      xdotool can only synthesise characters the X keysym table holds, so they arrived
      as nothing or as a box. Folding them is cheaper than teaching xdotool a compose
      sequence.
    * A lone trailing slash is the click of releasing the trigger, picked up at the end
      of the clip. It is only noise when it is the ONLY slash in the sentence: a real
      command such as ``/dance`` keeps both of its characters.
    * Collapsing whitespace and the leading space Whisper puts on every segment keeps
      the typed line free of the double spaces that make chat look broken.
    """
    text = text or ""
    for bad, good in _ASCII_FOLD.items():
        text = text.replace(bad, good)
    text = _WS.sub(" ", text).strip()
    text = _SPACE_BEFORE_PUNCT.sub(r"\1", text)
    if text.endswith("/") and text.count("/") == 1:
        text = text[:-1].rstrip()
    return text


def clip_for_chat(text: str, limit: int = CHAT_LIMIT) -> str:
    """Trim to a chat-safe length at a word boundary rather than mid-word."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    if " " in cut:
        cut = cut[:cut.rfind(" ")]
    return cut.rstrip(" ,;:")


# ---------------------------------------------------------------------------
# Controller
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Binding:
    """What the engine watches: one button, one axis or one raw hardware index."""
    sdl_button: str | None = None
    sdl_axis: str | None = None
    raw_button: int | None = None

    def describe(self) -> str:
        if self.raw_button is not None:
            return f"raw button {self.raw_button}"
        return self.sdl_button or self.sdl_axis or "none"


def parse_axis_name(spec: str | None) -> str | None:
    """Normalise a modifier axis from the config to an SDL axis name, or None.

    ``modifier.sdl_axis`` is written by the capture, which stores ``TRIGGER_RIGHT``;
    the SDL enum calls the same axis ``TRIGGERRIGHT``. Both spellings mean the axis, and
    accepting only one of them silently dropped half the captures.
    """
    if not spec:
        return None
    name = str(spec).strip().upper()
    for separator in ("CONTROLLER_AXIS_", "_", "-", " "):
        name = name.replace(separator, "")
    aliases = {"TRIGGERRIGHT": "TRIGGERRIGHT", "RTRIGGER": "TRIGGERRIGHT",
               "TRIGGERLEFT": "TRIGGERLEFT", "LTRIGGER": "TRIGGERLEFT"}
    return aliases.get(name)


class ControllerWatcher:
    """Polls SDL on the calling thread and decides when the trigger was pressed.

    The watcher owns two pieces of state that are easy to get wrong and expensive to
    debug, so they are named here:

    * the held modifiers. A combination fires only while all of them are down at the
      moment of the press; a modifier pressed on its own still reaches the game, because
      nothing here consumes or injects controller input.
    * the axis latch. An axis trigger fires on the transition from below the threshold
      to above it, never on a repeat: SDL emits CONTOLLERAXISMOTION for every value the
      stick passes through, so firing on "past the threshold" restarts the recording
      dozens of times during one pull.
    """

    def __init__(self, on_press):
        self.on_press = on_press
        self.binding = Binding()
        self.modifier_axis: str | None = None
        self._button_const: int | None = None
        self._axis_const: int | None = None
        self._modifier_const: int | None = None
        self._held_buttons: set[int] = set()
        self._held_axes: set[int] = set()
        self._axis_active = False
        self._last_press = 0.0
        self.combo_fired = False
        self._controllers: dict[int, Any] = {}
        self._joysticks: dict[int, Any] = {}
        self._capture: GestureCapture | None = None
        self._capture_guid: str | None = None

    # -- configuration ----------------------------------------------------
    def set_binding(self, binding: Binding, modifier_axis: str | None = None) -> None:
        self.binding = binding
        self.modifier_axis = modifier_axis
        self._button_const = self._axis_const = self._modifier_const = None
        if binding.raw_button is not None:
            log(f"Watching raw joystick button {binding.raw_button}")
        elif binding.sdl_button:
            self._button_const = SDL_BUTTONS.get(binding.sdl_button.upper())
            if self._button_const is None:
                raise ValueError(
                    f"'{binding.sdl_button}' is not an SDL button name. {_SDL_ONLY}")
        elif binding.sdl_axis:
            self._axis_const = SDL_AXES.get(binding.sdl_axis.upper())
            if self._axis_const is None:
                raise ValueError(
                    f"'{binding.sdl_axis}' is not an SDL axis name. {_SDL_ONLY}")
        if modifier_axis:
            self._modifier_const = SDL_AXES.get(modifier_axis)
            if self._modifier_const is None:
                raise ValueError(
                    f"'{modifier_axis}' is not an SDL axis name. {_SDL_ONLY}")
        log(f"Watching {binding.describe()}"
            + (f" with {modifier_axis} held" if modifier_axis else ""))

    def begin_capture(self, window_ms: int) -> GestureCapture:
        self._capture = GestureCapture(window_ms=window_ms)
        self._capture_guid = self.guid()
        return self._capture

    def take_capture(self) -> GestureCapture | None:
        capture, self._capture = self._capture, None
        return capture

    @property
    def capturing(self) -> bool:
        return self._capture is not None

    def guid(self) -> str | None:
        """The pad's SDL GUID, so a capture can be invalidated on a different pad."""
        for controller in list(self._controllers.values()):
            getter = getattr(controller, "get_guid_string", None)
            if callable(getter):
                try:
                    return getter()
                except Exception:
                    return None
        return None

    # -- lifecycle --------------------------------------------------------
    def start(self) -> None:
        pygame.init()
        sdl_controller.init()
        pygame.joystick.init()
        for index in range(sdl_controller.get_count()):
            self._open(index)
        if not self._controllers and not self._joysticks:
            log("No controller found yet; waiting for one to connect")

    def _open(self, device_index: int) -> None:
        try:
            if sdl_controller.is_controller(device_index):
                controller = sdl_controller.Controller(device_index)
                self._controllers[controller.as_joystick().get_instance_id()] = controller
                log(f"Controller: {controller.name}")
            else:
                joystick = pygame.joystick.Joystick(device_index)
                self._joysticks[joystick.get_instance_id()] = joystick
                log(f"Joystick (no SDL mapping, raw buttons only): {joystick.get_name()}")
        except Exception as exc:  # a pad that will not open must not stop the others
            log(f"Could not open device {device_index}: {exc}")

    def describe(self) -> list[str]:
        out = [f"{c.name} (mapped)" for c in self._controllers.values()]
        out += [f"{j.get_name()} (raw only)" for j in self._joysticks.values()]
        return out

    # -- decision ---------------------------------------------------------
    def _fire(self) -> None:
        wanted_held = (self._modifier_const is not None
                       and self._modifier_const in self._held_axes)
        if self._modifier_const is not None and not wanted_held:
            # The combination is incomplete, so this press belongs to the game. The
            # debounce is deliberately not touched here: charging a rejected press
            # against the next one made a correct combination fail whenever it followed
            # a bare press within 250 ms.
            self.combo_fired = False
            return
        now = time.monotonic()
        if now - self._last_press < 0.25:
            return
        self._last_press = now
        self.combo_fired = wanted_held
        if wanted_held:
            log("Combination held; recording")
        self.on_press()

    def pump(self, on_event=None) -> None:
        """Drain the SDL queue. ``on_event`` sees every event, for the capture window."""
        for event in pygame.event.get():
            event_type = event.type
            if on_event is not None:
                on_event(event)

            # Modifier state is updated for every axis event and every button, before
            # the trigger decision below, so a held modifier is known even when the
            # event that carries it is not the trigger itself.
            if event_type == pygame.CONTROLLERBUTTONDOWN:
                self._held_buttons.add(event.button)
            elif event_type == pygame.CONTROLLERBUTTONUP:
                self._held_buttons.discard(event.button)
            elif event_type == pygame.CONTROLLERAXISMOTION:
                if event.axis in (SDL_AXES["TRIGGERLEFT"], SDL_AXES["TRIGGERRIGHT"]):
                    if event.value > TRIGGER_AXIS_THRESHOLD:
                        self._held_axes.add(event.axis)
                    else:
                        self._held_axes.discard(event.axis)

            # Dispatch is a separate chain from the bookkeeping above: one event both
            # updates modifier state and may fire the trigger, so these cannot be
            # elif-linked to it.
            if event_type == pygame.CONTROLLERDEVICEADDED:
                self._open(event.device_index)
            elif event_type == pygame.CONTROLLERDEVICEREMOVED:
                self._controllers.pop(event.instance_id, None)
                # A modifier that was held when the pad vanished would stay latched
                # forever: the release event never arrives, so every later press of the
                # trigger would look like a complete combination.
                self._held_buttons.clear()
                self._held_axes.clear()
                self._axis_active = False
                log("Controller disconnected")
            elif event_type == pygame.JOYDEVICEADDED and self.binding.raw_button is not None:
                self._open(event.device_index)
            elif event_type == pygame.CONTROLLERBUTTONDOWN and self._button_const is not None:
                if event.button == self._button_const:
                    self._fire()
            elif event_type == pygame.CONTROLLERAXISMOTION and self._axis_const is not None:
                if event.axis == self._axis_const:
                    pressed = event.value > TRIGGER_AXIS_THRESHOLD
                    if pressed and not self._axis_active:
                        self._fire()
                    self._axis_active = pressed
            elif event_type == pygame.JOYBUTTONDOWN and self.binding.raw_button is not None:
                if event.button == self.binding.raw_button:
                    self._fire()


def capture_input(event, guid: str | None) -> dict | None:
    """Name one SDL event for the capture state machine, or None if it is not a press.

    The name handed over is SDL's, which is the namespace the config stores. There is no
    translation from a PAD name to an SDL name anywhere in this engine: that translation
    was the source of a silent mismatch where the configured button and the pressed
    button were two different indices.
    """
    name = getattr(event, "type", None)
    if name == pygame.CONTROLLERBUTTONDOWN:
        button = getattr(event, "button", None)
        if button is None:
            return None
        return {"kind": "button", "name": _BUTTON_NAMES.get(button, f"BUTTON_{button}"),
                "value": 1, "guid": guid}
    if name == pygame.CONTROLLERAXISMOTION:
        axis = getattr(event, "axis", None)
        if axis in (SDL_AXES["TRIGGERLEFT"], SDL_AXES["TRIGGERRIGHT"]):
            return {"kind": "axis", "name": _AXIS_NAMES[axis],
                    "value": getattr(event, "value", 0), "guid": guid}
    return None


# ---------------------------------------------------------------------------
# Microphone
# ---------------------------------------------------------------------------

class Recorder:
    """Collects float32 mono blocks while a stream callback appends them."""

    def __init__(self, device=None):
        self.device = device
        self.samplerate = SAMPLE_RATE
        self._chunks: list[np.ndarray] = []
        self._stream = None
        self._lock = threading.Lock()

    def start(self) -> None:
        self._chunks = []
        self._stream = sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="float32",
                                      device=self.device, blocksize=1024,
                                      callback=self._callback)
        # The device may run at a different rate than asked; the clips are measured and
        # posted at whatever it actually gave us, which keeps the duration honest.
        self.samplerate = int(getattr(self._stream, "samplerate", 0) or SAMPLE_RATE)
        self._stream.start()

    def _callback(self, indata, frames, time_info, status) -> None:
        if status:
            log(f"Audio status: {status}")
        with self._lock:
            self._chunks.append(indata[:, 0].copy())

    def stop(self) -> np.ndarray:
        with self._lock:
            stream, self._stream = self._stream, None
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception as exc:
                log(f"Could not close the microphone stream: {exc}")
        with self._lock:
            audio = (np.concatenate(self._chunks) if self._chunks
                     else np.zeros(0, dtype=np.float32))
            self._chunks = []
        return audio


# ---------------------------------------------------------------------------
# Transcription
# ---------------------------------------------------------------------------

class EngineTranscriber:
    """Posts a clip to the Whisper service, after the silence gate has accepted it.

    The gate is the whole reason this class exists rather than a bare call to
    ``speech``: a rejected clip must produce no request and no text, so the post is a
    callable handed to the gate and never invoked before the gate agrees.
    """

    def __init__(self, cfg: dict, *, url: str | None = None, token_file: str | None = None,
                 stage_dir: str | None = None, language: str | None = None,
                 timeout: float = 120.0, min_rms: float | None = None):
        self.cfg = cfg or {}
        section = self.cfg.get("speech") or {}
        self.url = str(url or section.get("url") or speech.DEFAULT_URL).rstrip("/")
        self.token_file = token_file or section.get("token_file")
        self.stage_dir = stage_dir or section.get("stage_dir")
        self.language = language or section.get("language") or "en"
        self.timeout = float(timeout)
        self.min_rms = min_rms
        self.last_gate: silence.GateResult | None = None

    def _token(self) -> str | None:
        if not self.token_file:
            return None
        try:
            return Path(self.token_file).read_text(encoding="utf-8").strip() or None
        except OSError:
            return None

    def _stage_clip(self, audio: np.ndarray, sample_rate: int) -> tuple[Path, float]:
        """Write the clip where the service can read it and return its duration."""
        import wave

        directory = Path(self.stage_dir or (Path.home() / ".cache" / "gamepadspeak"
                                           / "stt-stage"))
        directory.mkdir(parents=True, exist_ok=True)
        stem = f"gps-{os.getpid()}-{int(time.time() * 1000)}"
        path = directory / f"{stem}.wav"
        flat = np.asarray(audio, dtype=np.float32).reshape(-1)
        pcm = (np.clip(flat, -1.0, 1.0) * 32767.0).astype("<i2")
        with wave.open(str(path), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(int(sample_rate))
            handle.writeframes(pcm.tobytes())
        return path, flat.size / float(sample_rate)

    def _post(self, path: Path, service_path: str) -> str:
        import urllib.error
        import urllib.request

        body = {"path": service_path, "vad": True, "beam_size": 1}
        if self.language:
            body["language"] = self.language
        request = urllib.request.Request(self.url + "/transcribe",
                                         data=json.dumps(body).encode("utf-8"),
                                         method="POST")
        request.add_header("Content-Type", "application/json")
        token = self._token()
        if token:
            request.add_header("X-Auth-Token", token)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:200]
            except OSError:
                pass
            raise SpeechError(f"HTTP {exc.code} from /transcribe: {detail}") from exc
        except (urllib.error.URLError, OSError) as exc:
            raise SpeechError(f"cannot reach {self.url}/transcribe: {exc}") from exc
        except ValueError as exc:
            raise SpeechError(f"the service did not answer with JSON: {exc}") from exc
        text = " ".join((segment.get("text") or "").strip()
                        for segment in payload.get("segments", []))
        return clip_for_chat(tidy(text))

    def transcribe_checked(self, audio: np.ndarray,
                           sample_rate: int = SAMPLE_RATE) -> silence.GateResult:
        staged: list[Path] = []

        def post() -> str:
            path, seconds = self._stage_clip(audio, sample_rate)
            staged.append(path)
            try:
                # The duration is measured again by the gate; this is only logged so a
                # clip that transcribes badly can be told apart from one that was cut
                # short by the recorder.
                log(f"Posting {seconds:.2f}s of audio to {self.url}")
                return self._post(path, str(path))
            finally:
                for leftover in staged:
                    try:
                        leftover.unlink()
                    except OSError:
                        pass

        self.last_gate = silence.gate(self.cfg, audio, post, sample_rate=sample_rate,
                                      min_rms=self.min_rms, log=log)
        return self.last_gate


# ---------------------------------------------------------------------------
# Typing
# ---------------------------------------------------------------------------

class Injector:
    """Opens the chat box, types, sends, and closes it again.

    This class owns the *sequence* only. The keystrokes themselves are in
    ``helper/desktop_x11.py``, which is the one module that is platform-specific, so a
    port replaces that file and leaves this ordering alone.

    Every send is four keystrokes and three waits, and each wait exists because removing
    it produced a specific, reproducible fault:

    * Enter press then release in the same frame is coalesced by the client and the box
      never opens. ``ENTER_HOLD``, which lives with the key calls, is that gap.
    * Typing faster than the client's input frame drops characters. ``CHAR_DELAY`` is the
      floor.
    * Escape typed before the sent line has drained is consumed by the chat box's own
      handling and stays in the box. ``CLOSE_DELAY`` is the wait that stops that.
    """

    def __init__(self, char_delay: float = CHAR_DELAY, xdotool: str | None = None):
        self.char_delay = char_delay
        # An explicit path (or None for the PATH lookup) is how a test pins the binary.
        self.executable = xdotool

    def available(self) -> bool:
        return bool(self.executable or shutil.which("xdotool"))

    def type_text(self, text: str, delay: float | None = None) -> bool:
        """Type *text*. False means nothing was typed."""
        gap = self.char_delay if delay is None else delay
        return desktop.type_text(text, gap, self.executable)

    def deliver(self, text: str, open_key: str | None = "ENTER",
                close_key: str | None = "Escape", close_command: str | None = None,
                close_delay: float = CLOSE_DELAY,
                close_type_delay: float = CHAR_DELAY) -> bool:
        """The four-keystroke send. True only when the transcript really went out.

        ``close_command`` is accepted and deliberately ignored. Revision 2 closed the box
        with the client's own Escape, which is the keyboard twin of the controller's B
        press. The typed ``/click`` that used to do it was slower and it landed truncated
        often enough that the box stayed open, after which every later keystroke of the
        session went into chat. A caller passing a close command is asking for that
        behaviour back, so the argument stays in the signature and nothing acts on it.
        """
        if not self.available():
            log("xdotool is not installed, so nothing can be typed")
            return False
        if open_key:
            desktop.press(open_key, self.executable)
            time.sleep(0.12)
        if not self.type_text(text):
            if close_key:
                desktop.press(close_key, self.executable)
            return False
        time.sleep(0.04)
        desktop.press("Return", self.executable)
        if close_key:
            time.sleep(max(0.0, close_delay))
            desktop.press(close_key, self.executable)
        return True


# ---------------------------------------------------------------------------
# Focus
# ---------------------------------------------------------------------------
#
# The check is in helper/desktop_x11.py with the typing, because on every platform the
# answer comes from the same place as the ability to type. These two names stay here
# because the engine's tests patch them by name.

def active_window_name() -> str | None:
    return desktop.active_window_title()


def wow_is_frontmost() -> bool | None:
    return desktop.game_is_focused()


# ---------------------------------------------------------------------------
# Sounds
# ---------------------------------------------------------------------------

def tone(frequency: float, seconds: float = 0.08, volume: float = 0.2) -> np.ndarray:
    t = np.linspace(0, seconds, int(44_100 * seconds), endpoint=False)
    envelope = np.minimum(1.0, np.minimum(t / 0.01, (seconds - t) / 0.02))
    return (volume * envelope * np.sin(2 * np.pi * frequency * t)).astype("float32")


class Sounds:
    """Short generated tones. With the addon gone these are the only in-game feedback."""

    def __init__(self, enabled: bool):
        self.enabled = enabled
        self.start_tone = tone(880)
        self.stop_tone = np.concatenate([tone(660), tone(440)])
        self.error_tone = tone(220, 0.2)

    def play(self, which: np.ndarray) -> None:
        if not self.enabled:
            return
        try:
            sd.play(which, 44_100)
        except Exception as exc:  # a beep must never break the flow
            log(f"Sound failed: {exc}")


# ---------------------------------------------------------------------------
# Coordinator
# ---------------------------------------------------------------------------

class Coordinator:
    """The engine's state machine: idle, recording, finalizing, and the protocol.

    Every method that can be called from two threads says so. The protocol reader runs
    ``handle_command`` and the finalising thread runs ``_finish``; the recording state
    and the request id are the two fields they share, and both are guarded.
    """

    IDLE, RECORDING, FINALIZING = "idle", "recording", "finalizing"

    # Declared on the class as well as set in __init__: a Coordinator built without
    # __init__ (a test double, or any future reload path) still has every field the
    # protocol side touches. Removing these defaults turns such a double into an
    # AttributeError well away from the line that caused it.
    events = None
    revision = 0
    _request_id: int | None = None
    _cancelled: set[int] = frozenset()  # type: ignore[assignment]
    _capture = None
    _stopping = False

    def __init__(self, args):
        self.args = args
        self.watcher = ControllerWatcher(self.on_trigger)
        self.recorder = Recorder(device=getattr(args, "input_device", None))
        self.injector = Injector()
        self.sounds = Sounds(not getattr(args, "silent", False))
        self.transcriber: EngineTranscriber | None = None
        self.state = self.IDLE
        self.record_start = 0.0
        self._lock = threading.Lock()
        self.events = None if EMITTER is None else EMITTER
        self.revision = 0
        self._request_id = None
        self._cancelled = set()
        self._capture = None
        self._capture_armed_at = 0.0
        self._stopping = False

    # -- configuration ----------------------------------------------------
    def load_config(self) -> tuple[dict, bool]:
        """The config file this engine was pointed at, and whether it is usable.

        ``--config`` is passed by the UI, so it is the file the page shows. A file that
        exists and cannot be read or validated is a start-up fault the user has to fix:
        reporting it as fatal is what stops the supervisor restarting an engine that
        would fail the same way forever.
        """
        from gamepadspeak.core import config as core_config

        path = getattr(self.args, "config", None)
        return core_config.load(path), True

    def config(self) -> dict:
        """The configuration, with the command-line floor applied on top."""
        merged, _usable = self.load_config()
        merged = dict(merged)
        audio = dict(merged.get("audio") or {})
        if getattr(self.args, "min_rms", None) is not None:
            # An explicit --min-rms wins over the file, so a quiet microphone can be
            # tuned from the command line without editing anybody's saved settings.
            audio["min_rms"] = float(self.args.min_rms)
        merged["audio"] = audio
        return merged

    def _binding(self, cfg: dict) -> tuple[Binding, str | None]:
        trigger = cfg.get("trigger") or {}
        modifier = cfg.get("modifier") or {}
        raw = trigger.get("raw_button")
        binding = Binding(
            sdl_button=(trigger.get("sdl_button") or None),
            raw_button=(int(raw) if raw is not None else None),
        )
        # The flag wins when it is given, so the UI's mapping of the same key cannot be
        # overruled by a config file it wrote a moment earlier.
        axis = parse_axis_name(getattr(self.args, "modifiers", None)
                               or modifier.get("sdl_axis"))
        if binding.sdl_button is None and binding.raw_button is None:
            if getattr(self.args, "button", None):
                name = str(self.args.button).strip().upper()
                if name in SDL_BUTTONS:
                    binding = Binding(sdl_button=name)
                elif name in SDL_AXES:
                    binding = Binding(sdl_axis=name)
                else:
                    raise ValueError(f"'{self.args.button}' is not an SDL button name. "
                                     f"{_SDL_ONLY}")
        return binding, axis

    def apply_settings(self, cfg: dict | None = None) -> None:
        cfg = self.config() if cfg is None else cfg
        binding, axis = self._binding(cfg)
        self.watcher.set_binding(binding, axis)
        self.close_key = getattr(self.args, "close_key", None) or "Escape"
        self.open_key = getattr(self.args, "open_key", None) or "ENTER"
        log(f"Settings: trigger={binding.describe()} "
            f"modifier={axis or 'none'} open={self.open_key} close={self.close_key}")
        if binding.raw_button is None and not binding.sdl_button and not binding.sdl_axis:
            # Saying "ready" here reads as "it is listening", and it is not.
            log("NOT READY: no trigger is configured, so no press will do anything.")
            log("  capture one on the Pad screen, then start the engine again")

    # -- protocol ---------------------------------------------------------
    def emit(self, name: str, request_id: int | None = None, **fields) -> None:
        if self.events is None:
            return
        fields.setdefault("config_revision", self.revision)
        self.events.emit(name, request_id=request_id, **fields)

    def report_error(self, message: str, *, fatal: bool = False,
                     request_id: int | None = None, **detail) -> None:
        log(message)
        if self.events is None:
            return
        payload = dict(detail)
        payload["fatal"] = bool(fatal)
        self.emit("error", request_id=request_id, message=message, detail=payload)

    def handle_command(self, name: str, payload: dict) -> None:
        """One supervisor command. Runs on the protocol reader thread."""
        if name == "shutdown":
            # The flag first, so the main loop does not read the exit as a crash.
            self._stopping = True
        elif name == "cancel":
            self._cancel(payload)
        elif name == "capture_start":
            try:
                window = int(payload.get("window_ms", 5000))
            except (TypeError, ValueError):
                window = 5000
            self._capture = self.watcher.begin_capture(max(50, min(window, 10_000)))
            self._capture_armed_at = time.monotonic()
            # Name what is expected, in the order a hand does it. Half a second of silence
            # used to be the whole instruction, and the result was "nothing changed".
            log(f"Capturing: hold the trigger, then press the other button "
                f"({self._capture.window_ms / 1000:.0f} seconds)")
        elif name == "cancel_capture":
            self.watcher.take_capture()
            self._capture = None
            log("Controller capture cancelled")

    def _cancel(self, payload: dict) -> None:
        if self.state == self.RECORDING:
            self._cancel_recording("Cancelled")
            return
        if self.state == self.FINALIZING:
            target = payload.get("request_id", self._request_id)
            try:
                self._cancelled.add(int(target))
            except (TypeError, ValueError):
                pass
            log("Cancel requested; the pending transcript will be discarded")
            return
        log("Cancel requested; nothing is recording")

    def _capture_tick(self, event) -> None:
        capture = self._capture
        if capture is None:
            return
        fed = capture_input(event, self.watcher.guid())
        if fed is None:
            return
        result = capture.feed(fed)
        if result is None:
            return
        self._publish_capture(result)

    def _publish_capture(self, result) -> None:
        self.emit("pad_captured", capture={
            "sdl_button": result.sdl_button,
            "sdl_axis": result.sdl_axis,
            "pad_guid": result.pad_guid,
            "captured_at": result.captured_at,
            "window_ms": result.window_ms,
            "presses": list(result.presses),
            "ok": bool(result.ok),
            "reason": result.reason,
        })
        if result.ok:
            log(f"Gesture captured: {result.sdl_button} with {result.sdl_axis}")
        else:
            log(f"Capture did not complete: {result.reason}")
        self._capture = None

    def _capture_timeout_tick(self) -> None:
        """Answer a capture window that expired, so the page is never left spinning."""
        capture = self._capture
        if capture is None:
            return
        if getattr(capture, "_button", None) is None and getattr(capture, "_axis", None) is None:
            # Nothing pressed at all yet: a person aiming at the pad has not started
            # the gesture, so the window is left open until they do or the page cancels.
            return
        result = capture.result()
        # Only a finished gesture is published. A capture that is still half-done reports
        # ok=False with final=False, and treating that as an answer is what turned a five
        # second window into a one second one.
        if result.final and not result.ok:
            self._publish_capture(result)

    # -- recording --------------------------------------------------------
    def on_trigger(self) -> None:
        """One press of the configured trigger. Runs on the SDL polling thread."""
        # The state is read under the lock and acted on outside it. Calling
        # begin_recording() or end_recording() while holding it deadlocks against the
        # lock they take themselves, which presents as the whole engine freezing on the
        # first press of the session, with no event and no log line.
        with self._lock:
            state = self.state
        if state == self.IDLE:
            self.begin_recording()
        elif state == self.RECORDING:
            self.end_recording()
        else:
            log("Still finalizing, ignoring press")

    def begin_recording(self) -> None:
        try:
            self.recorder.start()
        except Exception as exc:
            self._error_tone()
            self.report_error(f"Could not start the microphone: {exc}", stage="recording")
            return
        with self._lock:
            # Re-read under the lock: a cancel landing between the decision above and
            # here must not be overwritten by a recording that then never stops.
            if self.state != self.IDLE:
                self.recorder.stop()
                return
            self.state = self.RECORDING
            self.record_start = time.monotonic()
            if self.events is not None:
                # Every recording gets an id, so a cancel or a late transcript can be
                # tied to the one it belongs to.
                self._request_id = (self._request_id or 100) + 1
                request_id = self._request_id
            else:
                request_id = None
        self.emit("recording", request_id=request_id)
        self.sounds.play(self.sounds.start_tone)
        log("Recording...")

    def end_recording(self) -> None:
        with self._lock:
            if self.state != self.RECORDING:
                return
            self.state = self.FINALIZING
            request_id = self._request_id
        audio = self.recorder.stop()
        rate = self.recorder.samplerate
        # The protocol gets this before the stop tone, which blocks while the device
        # drains.
        self.emit("transcribing", request_id=request_id)
        self.sounds.play(self.sounds.stop_tone)
        log(f"Stopped after {time.monotonic() - self.record_start:.1f}s, transcribing...")
        threading.Thread(target=self._finish, args=(audio, rate), daemon=True,
                         name="transcribe").start()

    def _cancel_recording(self, why: str) -> None:
        with self._lock:
            if self.state != self.RECORDING:
                return
            self.state = self.IDLE
            request_id = self._request_id
            self._request_id = None
        self.recorder.stop()
        self.sounds.play(self.sounds.stop_tone)
        log(f"{why}; nothing recorded")
        self.emit("cancelled", request_id=request_id, reason=why)

    def _error_tone(self) -> None:
        """The error beep, off the calling thread.

        ``sd.play`` blocks while the device drains, about a fifth of a second. On the
        finalising thread that wait sits inside the clip's latency budget and shows up
        as a gap between "transcribing" and the answer on the page.
        """
        sounds = self.sounds
        threading.Thread(target=sounds.play, args=(sounds.error_tone,), daemon=True).start()

    def _discarded(self, request_id: int | None) -> bool:
        return request_id is not None and request_id in self._cancelled

    def _finish(self, audio: np.ndarray, sample_rate: int = SAMPLE_RATE) -> None:
        started = time.monotonic()
        with self._lock:
            request_id = self._request_id
        gate: silence.GateResult | None = None
        text = ""
        failure: str | None = None
        try:
            transcriber = self.transcriber
            if transcriber is None:
                failure = "The engine has no transcriber configured."
            else:
                checked = transcriber.transcribe_checked(audio, sample_rate)
                gate = checked
                if checked.accepted:
                    text = checked.text
        except SpeechError as exc:
            failure = f"The speech service could not be used: {exc}"
        except Exception as exc:  # noqa: BLE001 - a bad clip must not kill the engine
            failure = f"Transcription failed: {type(exc).__name__}: {exc}"
        elapsed_ms = int((time.monotonic() - started) * 1000)
        try:
            if gate is not None and not gate.accepted:
                # The clip never left the machine, so there is nothing to type and no
                # hallucinated sentence to send. Say what it looked like instead.
                log(f"{gate.message} - nothing sent ({gate.seconds:.2f}s, rms {gate.rms:.5f})")
                self.report_error(gate.message, request_id=request_id, stage="silence",
                                  reason=gate.reason, seconds=round(gate.seconds, 3),
                                  rms=round(gate.rms, 5))
                self._error_tone()
                return
            if failure is not None or not text:
                message = failure or "Nothing was transcribed from that clip."
                log(f"{message} ({elapsed_ms}ms)")
                self.report_error(message, request_id=request_id, stage="transcription",
                                  milliseconds=elapsed_ms)
                self._error_tone()
                return
            if self._discarded(request_id):
                # The page stopped this one while the service was working. A transcript
                # that arrives after a cancel is dropped, never typed and never queued.
                log("Transcript discarded: the request was cancelled")
                self.emit("cancelled", request_id=request_id, reason="cancelled")
                return
            front = wow_is_frontmost()
            if front is False and not getattr(self.args, "any_app", False):
                name = active_window_name()
                message = f"The game is not the frontmost window ({name}); not typing."
                self.report_error(message, request_id=request_id, stage="injection",
                                  frontmost=name)
                self._error_tone()
                return
            self.emit("inserting", request_id=request_id)
            # repr so an invisible or unexpected trailing character is visible in the log.
            log(f"Transcript ({elapsed_ms}ms): {text!r}")
            if not self.injector.deliver(
                    text, getattr(self, "open_key", "ENTER"),
                    getattr(self, "close_key", "Escape"),
                    None,  # the typed close command is gone: Escape closes the box
                    getattr(self.args, "close_delay", CLOSE_DELAY),
                    getattr(self.args, "close_type_delay", CHAR_DELAY)):
                self.report_error("The transcript could not be typed; xdotool failed.",
                                  request_id=request_id, stage="injection")
                self._error_tone()
                return
            log("Sent")
            self._remember_delivery(text)
            self.emit("sent", request_id=request_id, text=text, milliseconds=elapsed_ms)
        finally:
            with self._lock:
                if self._request_id == request_id:
                    self._request_id = None
                self.state = self.IDLE

    def _remember_delivery(self, text: str) -> None:
        """Record that a phrase really reached the game, so the round trip can be graded.

        "Confirm by pressing the trigger" was the one check that could never go green on its
        own, and a dashboard with a permanent amber is a dashboard people stop reading. The
        engine is the only component that knows a phrase was typed into the game, so it writes
        the fact down and the check reads it.
        """
        try:
            import json
            from datetime import datetime, timezone

            from gamepadspeak.core import paths

            path = paths.state_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "last_sent_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "last_phrase": text[:160],
            }
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(temporary, path)
        except Exception:  # noqa: BLE001 - a record that cannot be written must not fail a send
            pass

    # -- main loop --------------------------------------------------------
    def run(self) -> None:
        cfg, _usable = self.load_config()
        self.revision = config_revision(cfg)
        if self.events is not None:
            self.events.set_revision(self.revision)

        self.transcriber = EngineTranscriber(cfg)
        # Heartbeats start before the slow start-up steps: a supervisor that hears
        # nothing for three seconds judges a healthy engine dead.
        if self.events is not None:
            threading.Thread(target=self._heartbeat_loop, daemon=True,
                             name="heartbeat").start()
        self.apply_settings(cfg)
        self.watcher.start()
        self.emit("ready", pid=os.getpid(), trigger=self.watcher.binding.describe(),
                  modifiers=[self.watcher.modifier_axis] if self.watcher.modifier_axis else [],
                  stt_mode="service")
        if EXIT_AFTER_READY:
            time.sleep(EXIT_AFTER_READY)
            return

        interval = max(0.5, float(getattr(self.args, "reload_seconds", 2.0) or 2.0))
        last_reload = time.monotonic()
        while not self._stopping:
            self.watcher.pump(self._capture_tick)
            self._capture_timeout_tick()
            now = time.monotonic()
            if now - last_reload > interval:
                last_reload = now
                self._maybe_reload()
            with self._lock:
                overran = (self.state == self.RECORDING
                           and now - self.record_start > float(self.args.max_seconds))
            if overran:
                log("Max duration reached, stopping")
                self.end_recording()
            time.sleep(0.01)

    def _maybe_reload(self) -> None:
        """Pick up a saved configuration without restarting the engine.

        The page writes the file, and nobody should have to restart a game to test a
        new floor. A file that has become unreadable is left alone: swapping in defaults
        because of a half-written save would change the microphone and the trigger under
        the user with no message at all.
        """
        try:
            cfg, _usable = self.load_config()
        except Exception:
            return
        revision = config_revision(cfg)
        if revision == self.revision:
            return
        self.revision = revision
        if self.events is not None:
            self.events.set_revision(revision)
        log("Configuration changed")
        try:
            self.apply_settings(cfg)
            self.transcriber = EngineTranscriber(cfg)
        except ValueError as exc:
            self.report_error(str(exc), stage="configuration")

    def _heartbeat_loop(self) -> None:
        interval = float(getattr(self.args, "heartbeat_interval", 1.0) or 1.0)
        while not self._stopping:
            self.emit("heartbeat")
            deadline = time.monotonic() + interval
            while not self._stopping and time.monotonic() < deadline:
                time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def run_check(args) -> None:
    """Print the engine's own view of the machine and exit. Nothing is left running."""
    print(f"Platform:       {platform.system()} / Python {platform.python_version()} "
          f"/ pygame {pygame.version.ver} (SDL "
          f"{'.'.join(map(str, pygame.get_sdl_version()))})")
    print(f"WoW dir:        {args.wow_dir} "
          f"{'(ok)' if Path(args.wow_dir).exists() else '(MISSING)'}")
    try:
        cfg, _usable = Coordinator(args).load_config()
    except Exception as exc:
        print(f"Configuration:  unreadable ({exc})")
        cfg = {}
    print(f"Config file:    {getattr(args, 'config', None) or 'the XDG default'}")
    trigger = (cfg.get("trigger") or {})
    modifier = (cfg.get("modifier") or {})
    print(f"Trigger:        {trigger.get('sdl_button') or 'none'}"
          + (f" (raw button {trigger.get('raw_button')})"
             if trigger.get("raw_button") is not None else "")
          + (f" with {modifier.get('sdl_axis')} held" if modifier.get("sdl_axis") else ""))
    print(f"Speech service: {speech.endpoint(cfg)}")
    print(f"Chat:           opens with {args.open_key}, sends with Enter, "
          f"closes with {args.close_key}")
    print(f"Chat length cap: {CHAT_LIMIT} characters (client limit is 255)")
    print(f"xdotool:        {shutil.which('xdotool') or 'MISSING: required to type anything'}")
    try:
        device = sd.query_devices(kind="input")
        print(f"Mic:            {device['name']}")
    except Exception as exc:
        print(f"Mic:            none ({exc})")
    watcher = ControllerWatcher(lambda: None)
    watcher.start()
    time.sleep(0.3)
    watcher.pump()
    names = watcher.describe()
    print(f"Controllers:    {len(names)}")
    for name in names:
        print(f"  - {name}")
    print(f"Frontmost app:  {active_window_name() or 'unknown'} "
          f"(game: {wow_is_frontmost()})")
    print()
    print("This was a check. Nothing was left running, so no press can do anything yet.")


def run_probe(args) -> None:
    """Print every controller event for a few seconds.

    A combination that does not fire has exactly two causes and they are
    indistinguishable from the log: the modifier never arrives, or it arrives on a
    different axis because xpad drivers disagree about which trigger is which.
    """
    pygame.init()
    sdl_controller.init()
    pygame.joystick.init()
    found = []
    for index in range(sdl_controller.get_count()):
        if sdl_controller.is_controller(index):
            found.append(f"{sdl_controller.Controller(index).name} (SDL controller)")
        else:
            found.append(f"{pygame.joystick.Joystick(index).get_name()} "
                         f"(raw joystick, no SDL mapping)")
    print(f"Devices: {found or 'none'}")
    print(f"Probing for {args.probe_seconds:.0f}s. Press the trigger on its own, then the")
    print("modifier on its own, then both together. Every event is printed as it arrives.")
    started = time.monotonic()
    while time.monotonic() - started < args.probe_seconds:
        for event in pygame.event.get():
            stamp = f"  {time.monotonic() - started:6.2f}s"
            if event.type == pygame.CONTROLLERBUTTONDOWN:
                print(f"{stamp}  BUTTON down  "
                      f"{_BUTTON_NAMES.get(event.button, event.button)} "
                      f"(index {event.button})")
            elif event.type == pygame.CONTROLLERBUTTONUP:
                print(f"{stamp}  BUTTON up    "
                      f"{_BUTTON_NAMES.get(event.button, event.button)}")
            elif event.type == pygame.CONTROLLERAXISMOTION:
                # Sticks rest at 0 and jitter; only real movement is worth a line.
                if abs(event.value) > 6000 or args.probe_verbose:
                    print(f"{stamp}  AXIS         "
                          f"{_AXIS_NAMES.get(event.axis, event.axis)} = {event.value}")
            elif event.type == pygame.JOYBUTTONDOWN:
                print(f"{stamp}  JOY BUTTON   {event.button}")
        time.sleep(0.005)
    print("Probe finished.")


def _install_import_failure(exc: BaseException) -> None:
    """Report an import failure through the protocol, before anything else can run.

    A missing desktop library is a start-up fault the user fixes once, so the supervisor
    must show the sentence rather than restart the engine into it.
    """
    if "--events" not in sys.argv:
        return
    missing = getattr(exc, "name", None)
    shadow = _diagnose_numpy_shadowing(exc) if missing == "numpy" else None
    if shadow:
        message = f"The engine cannot start: {shadow}"
    elif missing:
        message = (f"The engine cannot start: {exc}. Install {missing} in helper/.venv "
                   f"and start it again.")
    elif "PortAudio" in str(exc):
        # sounddevice raises this when the shared library is absent. That is a system
        # package, not a Python one, so "install it in the venv" would be wrong advice.
        message = (f"The engine cannot start: {exc}. Install the libportaudio2 system "
                   f"package and start it again.")
    else:
        message = (f"The engine cannot start: {exc}. Install the engine's dependencies "
                   f"in helper/.venv and start it again.")
    wire.Emitter(sys.stdout).emit("error", message=message,
                                  detail={"fatal": True,
                                          "error": type(exc).__name__,
                                          "module": missing,
                                          "argv": list(sys.argv[1:])})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="GamepadSpeak engine: controller-triggered speech to game chat")
    parser.add_argument("--wow-dir", default=os.environ.get("WOW_DIR") or str(default_wow_dir()),
                        help="the game's flavor directory (the one holding Interface)")
    parser.add_argument("--button", help="override the configured trigger with an SDL "
                                         "button or axis name, e.g. START or TRIGGERRIGHT")
    parser.add_argument("--raw-button", type=int,
                        help="use a raw joystick button index instead of an SDL name")
    parser.add_argument("--modifiers", default=None,
                        help="SDL axis to hold with the trigger, e.g. TRIGGERRIGHT; the "
                             "config's modifier.sdl_axis, passed by the UI")
    parser.add_argument("--language", help="speech language code, e.g. en")
    parser.add_argument("--stt-url", help="Whisper service base URL")
    parser.add_argument("--stt-token", help="file holding the service's shared token")
    parser.add_argument("--stt-stage", help="directory the service can read, one clip "
                                            "is staged there per attempt")
    parser.add_argument("--stt-timeout", type=float, default=120.0,
                        help="seconds to wait for a transcript (default 120)")
    parser.add_argument("--input-device", help="microphone device name or index")
    parser.add_argument("--min-rms", type=float, default=None,
                        help="silence floor, 0 to 1 (default: audio.min_rms from the "
                             "config). A clip quieter than this is never posted.")
    parser.add_argument("--open-key", default="ENTER",
                        help="key that opens the chat box (default ENTER, the client's "
                             "own Open Chat)")
    parser.add_argument("--close-key", default="Escape",
                        help="key that closes the chat box after sending (default "
                             "Escape); 'none' leaves the box to the client")
    parser.add_argument("--close-delay", type=float, default=CLOSE_DELAY,
                        help=f"seconds between sending and closing (default {CLOSE_DELAY})")
    parser.add_argument("--close-type-delay", type=float, default=CHAR_DELAY,
                        help="accepted and ignored: the typed close command is gone")
    parser.add_argument("--close-command", default="none",
                        help="accepted and ignored: the box is closed with --close-key")
    parser.add_argument("--silent", action="store_true", help="no start/stop tones")
    parser.add_argument("--max-seconds", type=float, default=60,
                        help="auto-stop a recording after this long (default 60)")
    parser.add_argument("--any-app", action="store_true",
                        help="type even when the game is not the frontmost window")
    parser.add_argument("--config", default=None,
                        help="configuration file to read (default: the XDG path)")
    # Protocol. Off by default: an install and every test that drives the engine by hand
    # sees exactly the human output it always saw.
    parser.add_argument("--events", action="store_true",
                        help="speak the JSONL worker protocol on stdout; the human log "
                             "then goes to stderr")
    parser.add_argument("--heartbeat-interval", type=float, default=1.0,
                        help="seconds between heartbeats in --events mode (default 1.0)")
    parser.add_argument("--reload-seconds", type=float, default=2.0,
                        help="seconds between config re-reads (default 2.0)")
    # Test hooks. A hidden flag is better than a monkeypatched constant: the supervisor's
    # restart budget and the real script can then be exercised together.
    parser.add_argument("--exit-after-ready", type=float, default=0.0, help=argparse.SUPPRESS)
    parser.add_argument("--check", action="store_true", help="print status and exit")
    parser.add_argument("--probe", action="store_true",
                        help="print every controller button and axis event for a few "
                             "seconds, then exit")
    parser.add_argument("--probe-seconds", type=float, default=20.0,
                        help="how long --probe listens (default 20)")
    parser.add_argument("--probe-verbose", action="store_true",
                        help="with --probe, also print stick jitter")
    return parser


def main() -> None:
    global EMITTER, EXIT_AFTER_READY, _log_stream

    _require_imports()
    args = build_parser().parse_args()
    if args.input_device is not None and str(args.input_device).isdigit():
        args.input_device = int(args.input_device)

    if args.probe:
        run_probe(args)
        return
    if args.check:
        run_check(args)
        return

    # The protocol is opt-in. When it is on, stdout carries events only and the human
    # lines move to stderr, so a supervisor parsing a line can never be fed a log line
    # while a person watching the terminal still sees everything.
    EXIT_AFTER_READY = float(args.exit_after_ready or 0.0)
    if args.events:
        EMITTER = wire.Emitter(sys.stdout, human=sys.stderr)
        _log_stream = sys.stderr

    coordinator = Coordinator(args)
    if EMITTER is not None:
        EMITTER.emit("starting", pid=os.getpid(), argv=list(sys.argv[1:]))
        try:
            coordinator.load_config()
        except Exception as exc:
            # Fatal start-up faults are reported, not restarted: a supervisor that
            # cycles an engine which fails identically every time never tells anybody.
            where = args.config or "the default configuration"
            coordinator.report_error(
                f"The configuration could not be read ({where}). Fix it in the settings "
                f"page, then start the engine again.",
                fatal=True, config_path=args.config, error=f"{type(exc).__name__}: {exc}")
            raise SystemExit(wire.FATAL_EXIT_CODE)
        try:
            wire.CommandReader(coordinator.handle_command).start()
        except OSError as exc:
            coordinator.report_error(f"The supervisor command channel failed: {exc}",
                                     fatal=True)
            raise SystemExit(wire.FATAL_EXIT_CODE)

    try:
        coordinator.run()
    except KeyboardInterrupt:
        log("Bye")


if __name__ == "__main__":
    try:
        main()
    except ImportError as exc:
        # Anything that got this far without the protocol is a start-up fault: report it
        # as a fatal event when the supervisor is listening, then exit non-zero. A bare
        # traceback here is the failure mode this block exists to remove.
        _install_import_failure(exc)
        raise
