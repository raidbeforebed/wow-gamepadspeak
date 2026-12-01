#!/usr/bin/env python3
"""Device enumeration, RMS and the single silence decision point."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from gamepadspeak.core import audio  # noqa: E402

failures = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}{(': ' + detail) if detail else ''}")
    if not ok:
        failures.append(name)


class FakeSD:
    default = (1, 0)
    devices = [
        {"name": "Speakers", "index": 0, "hostapi": 0, "max_input_channels": 0,
         "default_samplerate": 48000},
        {"name": "USB Mic", "index": 1, "hostapi": 0, "max_input_channels": 2,
         "default_samplerate": 16000},
        {"name": "Monitor of Speakers", "index": 2, "hostapi": 1, "max_input_channels": 2,
         "default_samplerate": 48000},
    ]
    hostapis = [{"name": "ALSA"}, {"name": "PulseAudio"}]

    @classmethod
    def query_devices(cls, device=None, kind=None):
        if device is not None:
            return next(d for d in cls.devices if d["index"] == device)
        return list(cls.devices)

    @classmethod
    def query_hostapis(cls):
        return list(cls.hostapis)

    @classmethod
    def rec(cls, frames, samplerate=16000, channels=1, dtype="float32", device=None):
        return [[0.5, -0.5]] * (frames // 2)

    @classmethod
    def wait(cls):
        return None


devices = audio.enumerate_inputs(FakeSD)
check("output-only devices are dropped", [d.index for d in devices] == [1, 2])
check("input devices keep their friendly names", devices[0].name == "USB Mic")
check("the host API name is attached", devices[0].hostapi == "ALSA")
check("a monitor source is flagged", devices[1].looks_like_monitor is True)
check("a real mic is not flagged", devices[0].looks_like_monitor is False)
check("the default input is flagged", devices[0].is_default is True)
check("device dicts are JSON-ready", devices[0].to_dict()["channels"] == 2)

check("Monitors are recognised case-insensitively",
      audio.enumerate_inputs(type("S", (), {
          "default": None,
          "query_devices": staticmethod(lambda: [
              {"name": "Monitor of Built-in Audio", "index": 0, "hostapi": 0,
               "max_input_channels": 1, "default_samplerate": 48000}]),
          "query_hostapis": staticmethod(lambda: []),
      }))[0].looks_like_monitor is True)
check("Stereo Mix is recognised as a monitor",
      audio.enumerate_inputs(type("S", (), {
          "default": None,
          "query_devices": staticmethod(lambda: [
              {"name": "Stereo Mix (Realtek)", "index": 0, "hostapi": 0,
               "max_input_channels": 1, "default_samplerate": 48000}]),
          "query_hostapis": staticmethod(lambda: []),
      }))[0].looks_like_monitor is True)
check("a broken enum means no devices",
      audio.enumerate_inputs(type("S", (), {
          "default": None,
          "query_devices": staticmethod(lambda: (_ for _ in ()).throw(RuntimeError())),
      })) == [])

check("stable_name returns a still-present exact name",
      audio.stable_name(devices, "USB Mic") == "USB Mic")
check("stable_name never falls back",
      audio.stable_name(devices, "Gone Mic") is None)
check("stable_name returns None when nothing is configured",
      audio.stable_name(devices, None) is None)

check("RMS of a full-scale square wave is 0.5",
      abs(audio.compute_rms([0.5, -0.5, 0.5, -0.5]) - 0.5) < 1e-9)
check("RMS of nothing is zero", audio.compute_rms([]) == 0.0)
check("RMS accepts nested samples",
      abs(audio.compute_rms([[0.5, -0.5], [0.5, -0.5]]) - 0.5) < 1e-9)

verdict = audio.silence_verdict(0.0, 2.0)
check("silence is flagged", verdict.silent is True and verdict.reason == "silence")
check("silence says what it is", verdict.message == "That looked like silence")
short = audio.silence_verdict(0.5, 0.1)
check("a short clip is too short", short.silent is True and short.reason == "too_short")
loud = audio.silence_verdict(0.02, 2.0)
check("sound above the floor passes", loud.silent is False and loud.reason == "ok")
check("a clip just under 0.25 s is too short",
      audio.silence_verdict(0.02, 0.249).reason == "too_short")
check("a clip of exactly 0.25 s is accepted",
      audio.silence_verdict(0.02, 0.25).silent is False)
check("RMS just under the floor is silence",
      audio.silence_verdict(0.0079, 2.0).reason == "silence")
check("RMS exactly at the floor passes",
      audio.silence_verdict(0.008, 2.0).silent is False)

reading = audio.level(2.0, "USB Mic", sd_module=FakeSD)
check("level records two seconds", abs(reading["seconds"] - 2.0) < 1e-6,
      str(reading["seconds"]))
check("level reports the RMS", abs(reading["rms"] - 0.5) < 1e-9)
check("level reports the peak", abs(reading["peak"] - 0.5) < 1e-9)
check("level has no error on success", reading["error"] is None)


class BrokenSD(FakeSD):
    @classmethod
    def rec(cls, *args, **kwargs):
        raise RuntimeError("device busy")


broken = audio.level(2.0, "USB Mic", sd_module=BrokenSD)
check("a failed open is returned, not raised", "device busy" in (broken["error"] or ""))
check("a failed open has zero seconds", broken["seconds"] == 0.0)

print()
if failures:
    print(f"FAILED: {len(failures)} -> {failures}")
    sys.exit(1)
print("all checks passed")
