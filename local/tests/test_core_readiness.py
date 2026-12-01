#!/usr/bin/env python3
"""Every readiness leg is independent, deterministic and never raises."""
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from gamepadspeak.core import audio, controller, readiness, speech  # noqa: E402
from gamepadspeak.core.results import FAIL, PASS, UNKNOWN, Leg, Report  # noqa: E402

os.environ.pop("DISPLAY", None)
os.environ.pop("WAYLAND_DISPLAY", None)

failures = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}{(': ' + detail) if detail else ''}")
    if not ok:
        failures.append(name)


check("the eight leg ids are stable, in order",
      readiness.LEG_IDS == ("session", "dependencies", "game_folder", "pad",
                            "microphone", "speech", "injection", "round_trip"),
      str(readiness.LEG_IDS))
check("there are exactly eight legs", len(readiness.LEG_IDS) == 8,
      str(len(readiness.LEG_IDS)))
check("no leg is called addon", "addon" not in readiness.LEG_IDS)
check("LEG_IDS matches the checkers, so no leg can be silently dropped",
      tuple(readiness._CHECKERS) == readiness.LEG_IDS,
      str(sorted(set(readiness._CHECKERS) ^ set(readiness.LEG_IDS))))

guarded = readiness.guard("x", "Thing", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
check("guard converts an exception to unknown", guarded.status == UNKNOWN)
check("guard records the exception", "boom" in guarded.detail.get("error", ""))
check("guard says the check could not run", "could not run" in guarded.message)
check("guard rejects a non-Leg", readiness.guard("x", "Thing", lambda: "nope").status == UNKNOWN)

wayland = readiness.check_session({"XDG_SESSION_TYPE": "wayland", "DISPLAY": ":0"})
check("Wayland fails", wayland.status == FAIL)
check("Wayland names the exact fix",
      wayland.fix == "Log into an X11 session; XTest typing does not work on Wayland")
check("X11 with a display passes",
      readiness.check_session({"XDG_SESSION_TYPE": "x11", "DISPLAY": ":0"}).status == PASS)
check("X11 without a display fails",
      readiness.check_session({"XDG_SESSION_TYPE": "x11"}).status == FAIL)
check("a tty session fails", readiness.check_session({
    "XDG_SESSION_TYPE": "tty", "DISPLAY": ":0"}).status == FAIL)
check("WAYLAND_DISPLAY alone is enough to fail", readiness.check_session({
    "DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-0"}).status == FAIL)

missing = readiness.check_dependencies(which=lambda name: None, ctypes_loader=lambda name: None)
check("missing dependencies fail", missing.status == FAIL)
check("missing dependencies name the apt packages",
      missing.fix == "apt install xdotool libportaudio2")
check("missing xdotool is named", "xdotool" in missing.message)
deps_ok = readiness.check_dependencies(which=lambda name: "/usr/bin/xdotool",
                                       ctypes_loader=lambda name: name == "libportaudio.so.2")
check("both dependencies together pass", deps_ok.status == PASS)
deps_bad = readiness.check_dependencies(which=lambda name: "/usr/bin/xdotool",
                                        ctypes_loader=lambda name: None)
check("missing PortAudio is named", "PortAudio" in deps_bad.message)

tmp = Path(tempfile.mkdtemp(prefix="gps-ready-"))
try:
    game = tmp / "game" / "_forever_"
    (game / "Interface" / "AddOns").mkdir(parents=True)
    folder = readiness.check_game_folder({"game_dir": str(game)})
    check("a configured game folder passes", folder.status == PASS)
    check("the found path is recorded", folder.detail.get("path") == str(game))
    missing_folder = readiness.check_game_folder({"game_dir": str(tmp / "nope")})
    check("a missing game folder fails", missing_folder.status == FAIL)
    check("the searched paths are listed", len(missing_folder.detail["checked"]) > 0)
    check("the game folder failure has a fix", bool(missing_folder.fix))

    check("the core has no addon check to call",
          not hasattr(readiness, "check_addon"),
          "revision 2 deleted the addon; a leftover checker would report a vanished "
          "component as ready")

    pads = [controller.PadInfo(0, "Pad One", "guid-1", True)]
    pad_ok = readiness.check_pad({"trigger": {"pad_guid": "guid-1"}}, prober=lambda: pads)
    check("a controller passes", pad_ok.status == PASS)
    check("the GUID is recorded", pad_ok.detail.get("guid") == "guid-1")
    pad_none = readiness.check_pad({}, prober=lambda: [])
    check("no controller fails", pad_none.status == FAIL)
    check("no controller has the exact wake message",
          pad_none.message == "No controller seen; press a button to wake it.")
    joystick = readiness.check_pad(
        {}, prober=lambda: [controller.PadInfo(0, "Joystick", "guid-j", False)])
    check("a non-controller joystick fails", joystick.status == FAIL)

    mic = audio.Device("USB Mic", 1, "ALSA", 2, 16000.0, True, False)
    monitor = audio.Device("Monitor of Speakers", 2, "PulseAudio", 2, 48000.0, False, True)
    calls = []

    def good_meter(duration=2.0, device=None):
        calls.append((duration, device))
        return {"rms": 0.02, "peak": 0.2, "seconds": 2.0, "error": None}

    mic_ok = readiness.check_microphone(
        {"audio": {"device": "USB Mic", "min_rms": 0.008}},
        enumerator=lambda: [mic], meter=good_meter)
    check("a live microphone passes", mic_ok.status == PASS)
    check("the configured name is used", calls == [(2.0, "USB Mic")])
    check("the RMS is recorded", mic_ok.detail.get("rms") == 0.02)

    monitor_leg = readiness.check_microphone(
        {"audio": {"device": "Monitor of Speakers"}},
        enumerator=lambda: [monitor], meter=good_meter)
    check("a monitor source fails", monitor_leg.status == FAIL)
    check("a monitor source says exactly what it is",
          monitor_leg.message == "This is a monitor source, not a microphone.")

    missing_mic = readiness.check_microphone(
        {"audio": {"device": "Gone Mic"}}, enumerator=lambda: [mic],
        meter=lambda **kwargs: {"rms": 0.2, "seconds": 2.0, "error": None})
    check("a vanished selected device fails", missing_mic.status == FAIL)
    check("a vanished device does not fall back",
          "no longer connected" in missing_mic.message)

    silent = readiness.check_microphone(
        {"audio": {"device": "USB Mic"}}, enumerator=lambda: [mic],
        meter=lambda duration=2.0, device=None: {
            "rms": 0.0, "seconds": 2.0, "error": None})
    # A quiet room is not a broken microphone. This leg used to fail here, and three of the
    # eight legs were red on a machine where everything worked, which teaches people to ignore
    # the screen entirely.
    check("silence is unknown, not a failure", silent.status == UNKNOWN, silent.status)
    check("silence says what it is", silent.message.startswith("That looked like silence"),
          silent.message)

    broken = readiness.check_microphone(
        {"audio": {"device": "USB Mic"}}, enumerator=lambda: [mic],
        meter=lambda duration=2.0, device=None: {
            "rms": 0.0, "seconds": 0.0, "error": "device busy"})
    check("a microphone open error fails", broken.status == FAIL)
    check("a microphone open error is surfaced", "device busy" in broken.message)
    check("no devices fails", readiness.check_microphone(
        {}, enumerator=lambda: [], meter=good_meter).status == FAIL)

    fake_speech = speech.SpeechResult("verified", True, "The service transcribed it.",
                                      {"stage": "verified", "transcript": "inc"})
    speech_ok = readiness.check_speech({}, verifier=lambda cfg: fake_speech)
    check("a verified speech route passes", speech_ok.status == PASS)
    fake_bad = speech.SpeechResult("unreachable", False, "Cannot reach it.",
                                   {"stage": "unreachable", "error_body": None})
    speech_bad = readiness.check_speech({}, verifier=lambda cfg: fake_bad)
    check("speech failure fails", speech_bad.status == FAIL)
    check("speech keeps the stage detail", speech_bad.detail.get("stage") == "unreachable")
    check("speech has a stage-specific fix", "speech.url" in (speech_bad.fix or ""))

    def xdotool(args):
        if args[0] == "search":
            return "101\n102\n"
        if args[0] == "getactivewindow":
            return "101\n"
        return ""

    inject_ok = readiness.check_injection({}, xdotool=xdotool)
    check("a visible focused game passes", inject_ok.status == PASS)
    check("the window id is recorded", inject_ok.detail.get("active_window") == "101")

    inject_unfocused = readiness.check_injection(
        {}, xdotool=lambda args: "101\n" if args[0] == "search" else "999\n")
    # Typing is a capability, not a coincidence: the page has to be in front to be read, so a
    # leg that demanded focus could never be green on a working machine.
    check("an unfocused game still passes, because typing is available",
          inject_unfocused.status == PASS, inject_unfocused.status)
    check("unfocused says the game is not in front",
          "not in front" in inject_unfocused.message, inject_unfocused.message)
    inject_missing = readiness.check_injection(
        {}, xdotool=lambda args: "" if args[0] == "search" else "1\n")
    check("an invisible game fails", inject_missing.status == FAIL)
    check("no xdotool fails", readiness.check_injection({}, xdotool=False).status == FAIL)

    # Pinned to an empty state so the suite does not depend on whether this machine has
    # ever delivered a phrase.
    trip = readiness.check_round_trip({}, state_reader=lambda: {})
    # The round trip is graded from what the engine recorded, not from a human tick.
    delivered = readiness.check_round_trip(
        {}, state_reader=lambda: {"last_sent_at": "2026-11-24T21:40:00+00:00",
                                  "last_phrase": "inc two mobs"})
    check("a delivered phrase makes the round trip pass", delivered.status == PASS,
          delivered.status)
    check("and it names the evidence", "2026-11-24T21:40:00" in delivered.message,
          delivered.message)
    nothing = readiness.check_round_trip({}, state_reader=lambda: {})
    check("nothing delivered stays unknown", nothing.status == UNKNOWN, nothing.status)
    check("round trip is unknown without evidence", trip.status == UNKNOWN)
    check("round trip never fakes a pass without evidence",
          trip.status == UNKNOWN and "No phrase has been delivered" in trip.message,
          trip.message)
    check("round trip is marked manual", trip.detail.get("manual") is True)

    for leg in (wayland, deps_ok, folder, pad_ok, mic_ok, speech_ok,
                inject_ok, trip):
        check(f"{leg.id} message is a non-empty single line",
              bool(leg.message) and "\n" not in leg.message)
        try:
            json.dumps(leg.detail)
            safe = True
        except (TypeError, ValueError):
            safe = False
        check(f"{leg.id} detail is JSON-safe", safe)

    only = readiness.run({}, only=["round_trip"])
    check("only selects one leg", [leg.id for leg in only.legs] == ["round_trip"])
    check("run returns a Report", isinstance(only, Report))
    skipped = readiness.run({}, only=["round_trip", "session"], skip=["session"])
    check("skip removes a leg", [leg.id for leg in skipped.legs] == ["round_trip"])
    check("a report is JSON-safe", isinstance(only.to_dict()["legs"], list))

    original = readiness._CHECKERS["round_trip"]
    readiness._CHECKERS["round_trip"] = (
        "Round trip", lambda cfg: (_ for _ in ()).throw(RuntimeError("probe died")))
    try:
        survived = readiness.run({}, only=["round_trip"])
    finally:
        readiness._CHECKERS["round_trip"] = original
    check("run never raises when a probe raises",
          survived.leg("round_trip").status == UNKNOWN)
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print()
if failures:
    print(f"FAILED: {len(failures)} -> {failures}")
    sys.exit(1)
print("all checks passed")
