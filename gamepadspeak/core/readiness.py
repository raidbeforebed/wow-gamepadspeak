"""The eight readiness legs, each independently and safely checked.

Eight is not an arbitrary count: revision 2 of ``docs/ui-spec.md`` deletes the addon,
so nothing in the game has to be installed and there is no in-game component left to
verify.  A ninth leg here would be a check that can only ever lie about a component
that no longer exists.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import inspect
import os
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Sequence

from . import audio, config, controller, gamefolder, speech
from .results import FAIL, PASS, UNKNOWN, Leg, Report

LEG_IDS = ("session", "dependencies", "game_folder", "pad", "microphone",
           "speech", "injection", "round_trip")

_X11_FIX = "Log into an X11 session; XTest typing does not work on Wayland"
_DEPENDENCY_FIX = "apt install xdotool libportaudio2"


def _message(text: str) -> str:
    return " ".join(str(text or "").split())


def _leg(leg_id: str, title: str, status: str, message: str,
         detail: dict | None = None, fix: str | None = None) -> Leg:
    return Leg(leg_id, title, status, _message(message), detail or {}, fix)


def guard(leg_id: str, title: str, fn: Callable[[], Leg]) -> Leg:
    try:
        result = fn()
        if not isinstance(result, Leg):
            raise TypeError("the check did not return a Leg")
        return result
    except Exception as exc:
        return _leg(leg_id, title, UNKNOWN,
                    f"The {title.lower()} check could not run.",
                    {"error": f"{type(exc).__name__}: {exc}"})


def check_session(env=None) -> Leg:
    environment = os.environ if env is None else env
    detail = {
        "XDG_SESSION_TYPE": environment.get("XDG_SESSION_TYPE"),
        "DISPLAY": environment.get("DISPLAY"),
        "WAYLAND_DISPLAY": environment.get("WAYLAND_DISPLAY"),
    }
    session_type = str(environment.get("XDG_SESSION_TYPE") or "").strip().lower()
    display = str(environment.get("DISPLAY") or "").strip()
    if environment.get("WAYLAND_DISPLAY") or session_type == "wayland":
        return _leg("session", "Session", FAIL,
                    "This is a Wayland session, so synthetic typing cannot work.",
                    detail, _X11_FIX)
    if session_type and session_type != "x11":
        return _leg("session", "Session", FAIL,
                    f"This is a {session_type} session, not an X11 session.",
                    detail, _X11_FIX)
    if not display:
        return _leg("session", "Session", FAIL,
                    "No X11 DISPLAY is available, so synthetic typing cannot work.",
                    detail, _X11_FIX)
    if env is None:
        socket = Path("/tmp/.X11-unix") / f"X{display.lstrip(':').split('.')[0]}"
        detail["x11_socket"] = str(socket)
        if Path("/tmp/.X11-unix").is_dir() and not socket.exists():
            return _leg("session", "Session", FAIL,
                        "DISPLAY is set but no X11 server socket is present.",
                        detail, _X11_FIX)
    return _leg("session", "Session", PASS,
                "The session is X11, so synthetic typing can reach the game.", detail)


def _portaudio_available(loader=None) -> tuple[bool, str | None]:
    names = ("portaudio", "libportaudio.so.2")
    if loader is not None:
        for name in names:
            try:
                if loader(name):
                    return True, name
            except Exception:
                continue
        return False, None
    for name in names:
        try:
            located = name if name.startswith("lib") else ctypes.util.find_library(name)
            if located:
                ctypes.CDLL(located)
                return True, located
        except OSError:
            continue
    return False, None


def check_dependencies(which=shutil.which, ctypes_loader=None) -> Leg:
    try:
        xdotool = which("xdotool")
    except Exception:
        xdotool = None
    portaudio, library = _portaudio_available(ctypes_loader)
    detail = {"xdotool": xdotool, "portaudio": library}
    missing = []
    if not xdotool:
        missing.append("xdotool")
    if not portaudio:
        missing.append("PortAudio")
    if missing:
        return _leg("dependencies", "Dependencies", FAIL,
                    f"Missing {' and '.join(missing)}; typing or microphone capture "
                    "cannot work.", detail, _DEPENDENCY_FIX)
    return _leg("dependencies", "Dependencies", PASS,
                "xdotool and PortAudio are both available.", detail)


def check_game_folder(cfg: dict) -> Leg:
    configured = cfg.get("game_dir")
    detection = gamefolder.detect(configured=configured)
    detail = {"path": detection.path, "checked": detection.checked,
              "configured": configured, "reason": detection.reason}
    if detection.path and gamefolder.looks_like_game_dir(detection.path):
        return _leg("game_folder", "Game folder", PASS,
                    f"World of Warcraft was found at {detection.path}.", detail)
    return _leg("game_folder", "Game folder", FAIL,
                "No game folder with Interface/AddOns was found; choose the folder "
                "that contains _forever_.", detail,
                "gamepadspeak config set-game-dir '<path to _forever_>'")


def check_pad(cfg: dict, prober=None) -> Leg:
    probe = controller.list_pads if prober is None else prober
    pads = probe() if callable(probe) else list(probe or [])
    pads = [p for p in pads if hasattr(p, "guid")]
    detail = {"pads": [p.__dict__ for p in pads]}
    if not pads:
        return _leg("pad", "Controller", FAIL,
                    "No controller seen; press a button to wake it.", detail,
                    "Connect a controller and press a button.")
    controllers = [p for p in pads if p.is_controller]
    if not controllers:
        return _leg("pad", "Controller", FAIL,
                    "A joystick is connected, but SDL does not recognize it as a "
                    "game controller.", detail, "Use a controller SDL recognizes.")
    configured = (cfg.get("trigger") or {}).get("pad_guid")
    chosen = next((p for p in controllers if configured and p.guid == configured),
                   controllers[0])
    detail.update({"name": chosen.name, "guid": chosen.guid, "index": chosen.index,
                   "is_controller": True})
    if configured and chosen.guid != configured:
        detail["configured_guid"] = configured
        detail["guid_changed"] = True
    return _leg("pad", "Controller", PASS,
                f"Controller connected: {chosen.name}.", detail)


def _call_meter(meter, duration: float, device: str) -> dict:
    try:
        parameters = inspect.signature(meter).parameters
    except (TypeError, ValueError):
        parameters = {}
    kwargs = {}
    if "duration" in parameters:
        kwargs["duration"] = duration
    if "device" in parameters:
        kwargs["device"] = device
    if kwargs or not parameters:
        return meter(**kwargs)
    try:
        return meter(duration, device)
    except TypeError:
        return meter()


def _reading_value(reading, key: str, default=0.0):
    if isinstance(reading, dict):
        return reading.get(key, default)
    return getattr(reading, key, default)


def check_microphone(cfg: dict, enumerator=None, meter=None) -> Leg:
    section = cfg.get("audio") or {}

    # With nothing injected this leg is the one that talks to PortAudio, so it runs in a
    # child process (see audio.probe_microphone). A segfault there used to kill the whole
    # app; now it is a red leg that says which library died. Tests inject an enumerator and
    # a meter and take the direct path, unchanged.
    probe_level = None
    if enumerator is None:
        try:
            report = audio.probe_microphone(section)
        except audio.ProbeCrashed as exc:
            return _leg("microphone", "Microphone", FAIL,
                        f"The audio stack failed while probing devices: {exc}",
                        {"probe_error": str(exc)},
                        "This is a PortAudio/ALSA fault rather than a setting. The rest of "
                        "the app keeps running because the probe has its own process.")
        devices = [d for d in (audio.Device(**entry) for entry in report.get("devices", []))
                   if hasattr(d, "name")]
        probe_level = report.get("level") or {"error": report.get("devices_error")
                                             or report.get("level_error")
                                             or "the probe returned no reading"}
    else:
        enumerate_fn = enumerator
        devices = enumerate_fn() if callable(enumerate_fn) else list(enumerate_fn or [])
        devices = [d for d in devices if hasattr(d, "name")]
    configured = section.get("device")
    detail = {"configured": configured,
              "devices": [d.to_dict() if hasattr(d, "to_dict") else str(d)
                          for d in devices]}
    if not devices:
        return _leg("microphone", "Microphone", FAIL,
                    "No microphone was seen.", detail,
                    "Connect a microphone and choose it in settings.")
    if configured:
        chosen = next((d for d in devices if d.name == configured), None)
        if chosen is None:
            return _leg("microphone", "Microphone", FAIL,
                        "The selected microphone is no longer connected; it did not "
                        "silently fall back to the default.", detail,
                        "Choose the microphone again in settings.")
    else:
        chosen = next((d for d in devices if d.is_default), devices[0])
    detail.update({"device": chosen.name, "index": chosen.index,
                   "looks_like_monitor": chosen.looks_like_monitor})
    if chosen.looks_like_monitor:
        return _leg("microphone", "Microphone", FAIL,
                    "This is a monitor source, not a microphone.", detail,
                    "Choose the microphone, not its monitor source.")
    if probe_level is not None:
        reading = probe_level
    else:
        meter_fn = audio.level if meter is None else meter
        reading = _call_meter(meter_fn, 2.0, chosen.name)
    error = _reading_value(reading, "error", None)
    if error:
        return _leg("microphone", "Microphone", FAIL,
                    f"The microphone could not be opened: {error}", detail,
                    "Check the microphone and choose it again.")
    rms = float(_reading_value(reading, "rms", 0.0) or 0.0)
    peak = float(_reading_value(reading, "peak", 0.0) or 0.0)
    seconds = float(_reading_value(reading, "seconds", 0.0) or 0.0)
    detail.update({"rms": rms, "peak": peak, "seconds": seconds})
    verdict = audio.silence_verdict(rms, seconds, float(section.get("min_rms", 0.008)))
    if verdict.silent:
        # The device opened and measured; the room was quiet. That is not a fault, and
        # reporting it red taught the person to ignore the whole screen - which is exactly
        # what happened: three of eight legs were red on a machine where everything worked.
        return _leg("microphone", "Microphone", UNKNOWN,
                    f"{verdict.message} Nothing is wrong that this can see: the device opened "
                    f"and measured {rms:.4f}, the floor is "
                    f"{float(section.get('min_rms', 0.008)):.4f}.",
                    detail, "Run the check again while speaking.")
    return _leg("microphone", "Microphone", PASS,
                f"The microphone {chosen.name} is picking up sound.", detail)


def check_speech(cfg: dict, verifier=None) -> Leg:
    verify_fn = speech.verify if verifier is None else verifier
    result = verify_fn(cfg)
    # "verified" is a real clip transcribed end to end. "ok" alone means the service answered
    # a health question, which is worth amber, and a missing clip (silent room, no microphone)
    # means this could not be tested at all - not that it is broken.
    if result.ok and result.stage == "verified":
        status = PASS
    elif result.ok and result.stage in {"reachable", "warming"}:
        status = UNKNOWN
    elif "clip could not be prepared" in (result.message or ""):
        status = UNKNOWN
    else:
        status = FAIL
    fix = None
    if status != PASS:
        if "401" in (result.message or "") or "token" in (result.message or "").lower():
            # The failure a person actually hits: the service is up and refuses the request.
            fix = ("The service rejected the token. Set the file that holds it on the Speech "
                   "screen, then restart the engine.")
        elif result.stage == "unreachable":
            fix = "Start the speech service and check speech.url and speech.token_file."
        elif result.stage == "warming":
            fix = "Load the speech model, then run the check again."
        else:
            fix = "Check the speech service logs and the staged clip path."
    return _leg("speech", "Speech", status, result.message, result.detail, fix)


def _xdotool(xdotool, args: list[str]) -> str:
    if callable(xdotool):
        try:
            output = xdotool(args)
        except TypeError:
            output = xdotool(*args)
    else:
        output = subprocess.run([str(xdotool), *args], capture_output=True, text=True,
                                timeout=10, check=False).stdout
    if isinstance(output, bytes):
        return output.decode("utf-8", "replace")
    if isinstance(output, tuple):
        output = output[0]
    return str(output or "")


def check_injection(cfg: dict, xdotool=None) -> Leg:
    executable = shutil.which("xdotool") if xdotool is None else xdotool
    if not executable:
        return _leg("injection", "Typing", FAIL,
                    "xdotool is not installed, so nothing can be typed.",
                    {"xdotool": None}, _DEPENDENCY_FIX)
    try:
        windows = _xdotool(executable, ["search", "--onlyvisible", "--name",
                                        "World of Warcraft"]).split()
        window_ids = [line.strip() for line in windows if line.strip().isdigit()]
        if not window_ids:
            return _leg("injection", "Typing", FAIL,
                        "xdotool cannot see the World of Warcraft window.",
                        {"window_ids": [], "xdotool": str(executable)},
                        "Start World of Warcraft and run the check again.")
        active = _xdotool(executable, ["getactivewindow"]).strip()
        focused = active in window_ids
        detail = {"window_ids": window_ids, "active_window": active,
                  "focused": focused, "xdotool": str(executable)}
        # What matters is whether typing *can* work, not whether the game happens to be in
        # front while this page is being read: the page has to be in front to be read, so a
        # check that demanded focus could never be green on a working machine. The window is
        # found, xdotool is present, X11 is the session: typing is available, and the engine
        # itself refuses to type into an unfocused window at the moment it types.
        if focused:
            return _leg("injection", "Typing", PASS,
                        "The game window is visible, focused, and xdotool can reach it.", detail)
        return _leg("injection", "Typing", PASS,
                    "Typing is available: xdotool can see the game window. It is not in front "
                    "right now, which is expected while you read this page.", detail)
    except Exception as exc:
        return _leg("injection", "Typing", UNKNOWN,
                    "xdotool could not inspect the game window.",
                    {"error": f"{type(exc).__name__}: {exc}"})


def _read_state() -> dict:
    """What the engine last recorded, or an empty dict."""
    try:
        import json

        from . import paths

        return json.loads(paths.state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def check_round_trip(cfg: dict, state_reader=None) -> Leg:
    """Has a phrase actually reached the game? The engine records every delivery."""
    read_state = _read_state if state_reader is None else state_reader
    state = read_state() or {}
    sent_at = state.get("last_sent_at")
    if not sent_at:
        return _leg("round_trip", "Round trip", UNKNOWN,
                    "No phrase has been delivered yet, so this cannot be judged. The engine "
                    "records each delivery; press the trigger once and this will answer "
                    "itself.",
                    {"manual": True, "last_sent_at": None},
                    "Press the trigger in game and confirm the phrase arrives in chat.")
    detail = {"last_sent_at": sent_at, "last_phrase": state.get("last_phrase")}
    return _leg("round_trip", "Round trip", PASS,
                f"A phrase was typed into the game at {sent_at}.", detail)


_CHECKERS = {
    "session": ("Session", lambda cfg: check_session()),
    "dependencies": ("Dependencies", lambda cfg: check_dependencies()),
    "game_folder": ("Game folder", check_game_folder),
    "pad": ("Controller", check_pad),
    "microphone": ("Microphone", check_microphone),
    "speech": ("Speech", check_speech),
    "injection": ("Typing", check_injection),
    "round_trip": ("Round trip", check_round_trip),
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def run(cfg: dict | None = None, only: Sequence[str] | None = None,
        skip: Sequence[str] = ()) -> Report:
    if cfg is None:
        try:
            cfg = config.load()
        except config.ConfigError as exc:
            legs = [_leg("session", "Session", FAIL,
                         f"The configuration could not be loaded: {exc}",
                         {"error": str(exc)}, "gamepadspeak config migrate")]
            for leg_id in LEG_IDS[1:]:
                legs.append(_leg(leg_id, _CHECKERS[leg_id][0], UNKNOWN,
                                 "Skipped because the configuration could not be loaded.",
                                 {"skipped": True}))
            return Report(legs, _now())
    wanted = list(LEG_IDS) if only is None else [i for i in LEG_IDS if i in set(only)]
    skipped = set(skip)
    legs: list[Leg] = []
    for leg_id in wanted:
        if leg_id in skipped:
            continue
        title, checker = _CHECKERS[leg_id]
        legs.append(guard(leg_id, title, lambda checker=checker: checker(cfg)))
    return Report(legs, _now())
