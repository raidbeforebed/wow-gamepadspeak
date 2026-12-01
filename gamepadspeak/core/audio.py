"""Input devices, a small level meter and the one silence decision point.

PortAudio is reached through ``ctypes`` so this package stays standard-library only.
Tests and callers may inject a sounddevice-shaped object instead.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import math
import time
from dataclasses import dataclass
from typing import Sequence

_PA_FLOAT32 = 0x00000001
_PA_RAISE = 0x00000002


@dataclass(frozen=True)
class Device:
    name: str
    index: int
    hostapi: str
    channels: int
    default_samplerate: float
    is_default: bool
    looks_like_monitor: bool

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "index": self.index,
            "hostapi": self.hostapi,
            "channels": self.channels,
            "default_samplerate": self.default_samplerate,
            "is_default": self.is_default,
            "looks_like_monitor": self.looks_like_monitor,
        }


@dataclass(frozen=True)
class SilenceVerdict:
    silent: bool
    reason: str
    message: str


class _PaDeviceInfo(ctypes.Structure):
    _fields_ = [
        ("structVersion", ctypes.c_int),
        ("name", ctypes.c_char_p),
        ("hostApi", ctypes.c_int),
        ("maxInputChannels", ctypes.c_int),
        ("maxOutputChannels", ctypes.c_int),
        ("defaultLowInputLatency", ctypes.c_double),
        ("defaultLowOutputLatency", ctypes.c_double),
        ("defaultHighInputLatency", ctypes.c_double),
        ("defaultHighOutputLatency", ctypes.c_double),
        ("defaultSampleRate", ctypes.c_double),
    ]


class _PaHostApiInfo(ctypes.Structure):
    _fields_ = [
        ("structVersion", ctypes.c_int),
        ("type", ctypes.c_int),
        ("index", ctypes.c_int),
        ("name", ctypes.c_char_p),
        ("deviceCount", ctypes.c_int),
        ("defaultInputDevice", ctypes.c_int),
        ("defaultOutputDevice", ctypes.c_int),
    ]


class _PaStreamParameters(ctypes.Structure):
    _fields_ = [
        ("device", ctypes.c_int),
        ("channelCount", ctypes.c_int),
        ("sampleFormat", ctypes.c_ulong),
        ("suggestedLatency", ctypes.c_double),
        ("hostApiSpecificStreamInfo", ctypes.c_void_p),
    ]


_PA_CALLBACK = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p,
                                ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong,
                                ctypes.c_void_p)


def _load_portaudio():
    for name in (ctypes.util.find_library("portaudio"), "libportaudio.so.2",
                 "libportaudio.dylib", "portaudio.dll"):
        if not name:
            continue
        try:
            pa = ctypes.CDLL(name)
        except OSError:
            continue
        pa.Pa_Initialize.restype = ctypes.c_int
        pa.Pa_Terminate.restype = ctypes.c_int
        pa.Pa_GetDeviceCount.restype = ctypes.c_int
        pa.Pa_GetDeviceInfo.argtypes = [ctypes.c_int]
        pa.Pa_GetDeviceInfo.restype = ctypes.POINTER(_PaDeviceInfo)
        pa.Pa_GetHostApiInfo.argtypes = [ctypes.c_int]
        pa.Pa_GetHostApiInfo.restype = ctypes.POINTER(_PaHostApiInfo)
        pa.Pa_GetDefaultInputDevice.restype = ctypes.c_int
        pa.Pa_OpenStream.argtypes = [
            ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(_PaStreamParameters),
            ctypes.POINTER(_PaStreamParameters), ctypes.c_double, ctypes.c_ulong,
            ctypes.c_ulong, _PA_CALLBACK, ctypes.c_void_p,
        ]
        pa.Pa_OpenStream.restype = ctypes.c_int
        pa.Pa_StartStream.argtypes = [ctypes.c_void_p]
        pa.Pa_StartStream.restype = ctypes.c_int
        pa.Pa_StopStream.argtypes = [ctypes.c_void_p]
        pa.Pa_CloseStream.argtypes = [ctypes.c_void_p]
        return pa
    return None


def _monitor_name(name: str) -> bool:
    lowered = (name or "").lower()
    return ".monitor" in lowered or "monitor of" in lowered or "stereo mix" in lowered


def enumerate_inputs(sd_module=None) -> list[Device]:
    if sd_module is not None:
        try:
            raw_devices = sd_module.query_devices()
            hostapis = []
            query_hostapis = getattr(sd_module, "query_hostapis", None)
            if callable(query_hostapis):
                hostapis = list(query_hostapis())
            default = getattr(sd_module, "default", None)
            default_input = None
            try:
                default_input = default[0] if default is not None else None
            except (TypeError, KeyError, IndexError):
                default_input = getattr(default, "device", [None])[0]
            devices: list[Device] = []
            for position, info in enumerate(raw_devices):
                channels = int(info.get("max_input_channels", info.get("channels", 0)) or 0)
                if channels <= 0:
                    continue
                index = int(info.get("index", position))
                host = info.get("hostapi", 0)
                host_name = ""
                if isinstance(host, int) and 0 <= host < len(hostapis):
                    host_name = str(hostapis[host].get("name", ""))
                name = str(info.get("name", f"Input {index}"))
                devices.append(Device(
                    name=name,
                    index=index,
                    hostapi=host_name,
                    channels=channels,
                    default_samplerate=float(info.get("default_samplerate", 0.0) or 0.0),
                    is_default=(default_input is not None and index == int(default_input)),
                    looks_like_monitor=_monitor_name(name),
                ))
            return sorted(devices, key=lambda d: d.index)
        except Exception:
            return []

    pa = _load_portaudio()
    if pa is None or pa.Pa_Initialize() != 0:
        return []
    try:
        count = int(pa.Pa_GetDeviceCount())
        default_input = int(pa.Pa_GetDefaultInputDevice())
        devices = []
        for index in range(max(0, count)):
            info = pa.Pa_GetDeviceInfo(index)
            if not info or info.contents.maxInputChannels <= 0:
                continue
            name = (info.contents.name or b"").decode("utf-8", "replace")
            host = pa.Pa_GetHostApiInfo(info.contents.hostApi)
            host_name = ""
            if host:
                host_name = (host.contents.name or b"").decode("utf-8", "replace")
            devices.append(Device(
                name=name,
                index=index,
                hostapi=host_name,
                channels=int(info.contents.maxInputChannels),
                default_samplerate=float(info.contents.defaultSampleRate),
                is_default=(index == default_input),
                looks_like_monitor=_monitor_name(name),
            ))
        return devices
    except Exception:
        return []
    finally:
        try:
            pa.Pa_Terminate()
        except Exception:
            pass


def stable_name(devices: Sequence[Device], configured: str | None) -> str | None:
    if configured is None:
        return None
    for device in devices:
        if device.name == configured:
            return configured
    return None


def _numeric(value) -> float | None:
    """A float for anything numeric, including numpy scalars.

    ``numpy.float32`` is not a subclass of ``float``. Testing with
    ``isinstance(value, (int, float))`` silently drops every sample of a numpy
    array, which reads back as an RMS of 0.0 for perfectly good audio.
    """
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _floats(samples) -> list[float]:
    out: list[float] = []
    if samples is None:
        return out
    if isinstance(samples, (bytes, bytearray)):
        import struct
        count = len(samples) // 4
        return list(struct.unpack(f"<{count}f", samples[:count * 4]))
    single = _numeric(samples)
    if single is not None:
        return [single]
    try:
        iterator = iter(samples)
    except TypeError:
        return out
    for value in iterator:
        number = _numeric(value)
        if number is not None:
            out.append(number)
        elif isinstance(value, (bytes, bytearray)):
            out.extend(_floats(value))
        else:
            try:
                out.extend(_floats(value))
            except TypeError:
                continue
    return out


def compute_rms(samples: Sequence[float]) -> float:
    values = _floats(samples)
    if not values:
        return 0.0
    return math.sqrt(sum(value * value for value in values) / len(values))


def _portaudio_level(duration: float, device) -> dict:
    pa = _load_portaudio()
    if pa is None or pa.Pa_Initialize() != 0:
        return {"rms": 0.0, "peak": 0.0, "seconds": 0.0,
                "error": "PortAudio is not available"}
    stream = ctypes.c_void_p()
    chunks: list[list[float]] = []
    callback_ref = None
    try:
        count = int(pa.Pa_GetDeviceCount())
        default_input = int(pa.Pa_GetDefaultInputDevice())
        if device is None:
            index = default_input
        elif isinstance(device, int) and not isinstance(device, bool):
            index = device
        else:
            index = None
            for candidate in range(max(0, count)):
                info = pa.Pa_GetDeviceInfo(candidate)
                if info and (info.contents.name or b"").decode("utf-8", "replace") == str(device):
                    index = candidate
                    break
            if index is None:
                return {"rms": 0.0, "peak": 0.0, "seconds": 0.0,
                        "error": f"no input device named {device}"}
        if index < 0 or index >= count:
            return {"rms": 0.0, "peak": 0.0, "seconds": 0.0,
                    "error": "no default input device"}
        info = pa.Pa_GetDeviceInfo(index)
        if not info or info.contents.maxInputChannels <= 0:
            return {"rms": 0.0, "peak": 0.0, "seconds": 0.0,
                    "error": "the selected device has no input channels"}
        samplerate = float(info.contents.defaultSampleRate) or 16000.0
        params = _PaStreamParameters(
            device=index,
            channelCount=1,
            sampleFormat=_PA_FLOAT32,
            suggestedLatency=float(info.contents.defaultLowInputLatency),
            hostApiSpecificStreamInfo=None,
        )

        def callback(input_ptr, _output, frames, _time, _status, _user):
            if input_ptr:
                chunks.append(_floats(ctypes.string_at(input_ptr, int(frames) * 4)))
            return 0

        callback_ref = _PA_CALLBACK(callback)
        opened = pa.Pa_OpenStream(ctypes.byref(stream), ctypes.byref(params), None,
                                  samplerate, 1024, 0, callback_ref, None)
        if opened != 0:
            return {"rms": 0.0, "peak": 0.0, "seconds": 0.0,
                    "error": f"PortAudio could not open the device (error {opened})"}
        if pa.Pa_StartStream(stream) != 0:
            return {"rms": 0.0, "peak": 0.0, "seconds": 0.0,
                    "error": "PortAudio could not start the stream"}
        time.sleep(max(0.0, float(duration)))
        try:
            pa.Pa_StopStream(stream)
        except Exception:
            pass
        values = [value for chunk in chunks for value in chunk]
        seconds = (len(values) / samplerate) if samplerate else 0.0
        return {
            "rms": compute_rms(values),
            "peak": max((abs(value) for value in values), default=0.0),
            "seconds": seconds,
            "error": None,
        }
    except Exception as exc:
        return {"rms": 0.0, "peak": 0.0, "seconds": 0.0,
                "error": f"{type(exc).__name__}: {exc}"}
    finally:
        try:
            if stream:
                pa.Pa_CloseStream(stream)
        except Exception:
            pass
        try:
            pa.Pa_Terminate()
        except Exception:
            pass


def level(duration: float = 2.0, device: str | int | None = None,
          sd_module=None) -> dict:
    if sd_module is None:
        return _portaudio_level(duration, device)
    try:
        samplerate = 16000
        try:
            info = sd_module.query_devices(device, "input")
            if isinstance(info, dict):
                samplerate = int(info.get("default_samplerate") or samplerate)
        except Exception:
            pass
        frames = max(1, int(float(duration) * samplerate))
        recorded = sd_module.rec(frames, samplerate=samplerate, channels=1,
                                 dtype="float32", device=device)
        wait = getattr(sd_module, "wait", None)
        if callable(wait):
            wait()
        values = _floats(recorded)
        return {
            "rms": compute_rms(values),
            "peak": max((abs(value) for value in values), default=0.0),
            "seconds": len(values) / float(samplerate),
            "error": None,
        }
    except Exception as exc:
        return {"rms": 0.0, "peak": 0.0, "seconds": 0.0,
                "error": f"{type(exc).__name__}: {exc}"}


def silence_verdict(rms: float, seconds: float, min_rms: float = 0.008,
                    min_seconds: float = 0.25) -> SilenceVerdict:
    if seconds < min_seconds:
        return SilenceVerdict(True, "too_short",
                               "That clip was too short to be speech")
    if rms < min_rms:
        return SilenceVerdict(True, "silence", "That looked like silence")
    return SilenceVerdict(False, "ok", "The clip contains audible speech")

class ProbeCrashed(RuntimeError):
    """The audio stack died while being asked a question.

    A Python `except` cannot catch a segfault, and PortAudio has segfaulted this
    application while probing devices on a machine with several ALSA and PipeWire plugins
    (reported 2026-11-23: a wall of ALSA plugin warnings, then SIGSEGV, then the whole app
    was gone while the browser tab it had opened stayed behind). So every call that enters
    PortAudio from the UI happens in a child process, where a crash costs a red leg and one
    line of explanation instead of the session.
    """


_PROBE_CHILD = r"""
import json, sys
sys.path[:0] = [p for p in json.loads(sys.argv[1]) if p]
from gamepadspeak.core import audio

section = json.loads(sys.argv[2])
out = {}

def via_sounddevice():
    # PortAudio through the binding the engine already uses. The ctypes enumeration
    # segfaults on this machine (PortAudio complains about the ALSA dmix slave and dies)
    # while sounddevice enumerates the same devices happily and has done for weeks in the
    # CLI. One binding on the path that has to work anyway.
    import sounddevice as sd
    infos = sd.query_devices()
    apis = sd.query_hostapis()
    default_in = sd.default.device[0] if getattr(sd, "default", None) else -1
    found = []
    for index, info in enumerate(infos):
        if info.get("max_input_channels", 0) <= 0:
            continue
        api = apis[info["hostapi"]]["name"] if info.get("hostapi") is not None else ""
        found.append({
            "name": info.get("name", f"device {index}"),
            "index": index,
            "hostapi": api,
            "channels": info.get("max_input_channels", 0),
            "default_samplerate": float(info.get("default_samplerate") or 0),
            "is_default": index == default_in,
            "looks_like_monitor": audio._monitor_name(info.get("name", "")),
        })
    return [audio.Device(**entry) for entry in found]

devices = []
try:
    devices = via_sounddevice()
    if not devices:
        devices = audio.enumerate_inputs()
    out["devices"] = [d.to_dict() for d in devices]
except BaseException as exc:                       # noqa: BLE001 - the child must always answer
    try:
        devices = audio.enumerate_inputs()
        out["devices"] = [d.to_dict() for d in devices]
    except BaseException as second:                # noqa: BLE001
        out["devices_error"] = f"{type(exc).__name__}: {exc} / {type(second).__name__}: {second}"
        devices = []
if devices:
    try:
        out["level"] = audio.level(2.0, section.get("device"))
    except BaseException as exc:                   # noqa: BLE001
        out["level_error"] = f"{type(exc).__name__}: {exc}"
sys.stdout.write(json.dumps(out))
"""


def probe_microphone(section: dict | None = None, timeout: float = 20.0) -> dict:
    """Enumerate input devices and take a two second reading, in a child process.

    Returns {"devices": [...], "level": {...}} on success. Raises ProbeCrashed when the
    child dies or hangs, with whatever the audio stack managed to say, because that text is
    the only diagnosis available for a segfault in a C library.
    """
    import json
    import os
    import subprocess
    import sys

    payload = json.dumps([p for p in sys.path if p])
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p)
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _PROBE_CHILD, payload, json.dumps(section or {})],
            capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired as exc:
        raise ProbeCrashed(f"the audio stack did not answer within {timeout:.0f}s") from exc
    except OSError as exc:
        raise ProbeCrashed(f"the audio probe could not be started: {exc}") from exc

    if proc.returncode != 0:
        lines = [ln for ln in (proc.stderr or "").strip().splitlines() if ln.strip()]
        tail = lines[-1][:200] if lines else "no output"
        how = ("crashed" if proc.returncode < 0 else f"exited {proc.returncode}")
        raise ProbeCrashed(f"the audio stack {how} while listing devices: {tail}")
    try:
        return json.loads(proc.stdout or "{}")
    except ValueError as exc:
        raise ProbeCrashed("the audio probe returned something that was not JSON") from exc

