"""Controller discovery and the pure gesture-capture state machine."""
from __future__ import annotations

import ctypes
import ctypes.util
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

_AXIS_THRESHOLD = 16000
_TRIGGER_KEYS = ("kind", "name", "value", "order", "guid")


@dataclass(frozen=True)
class PadInfo:
    index: int
    name: str
    guid: str
    is_controller: bool


@dataclass(frozen=True)
class Capture:
    ok: bool
    sdl_button: str | None
    sdl_axis: str | None
    pad_guid: str | None
    captured_at: str | None
    window_ms: int
    presses: list[dict] = field(default_factory=list)
    reason: str | None = None
    #: False while the gesture is still in progress. "Waiting for the second half of the
    #: gesture" used to be returned as a failure, and the engine published it a second after
    #: the capture started, which is why a five second window behaved like a one second one.
    final: bool = True

    def to_config(self) -> dict:
        if not self.ok:
            return {}
        return {
            "trigger": {
                "sdl_button": self.sdl_button,
                "pad_guid": self.pad_guid,
                "captured_at": self.captured_at,
            },
            "modifier": {"sdl_axis": self.sdl_axis},
        }


def _default_sdl():
    name = ctypes.util.find_library("SDL2") or "libSDL2-2.0.so.0"
    sdl = ctypes.CDLL(name)
    sdl.SDL_Init.argtypes = [ctypes.c_uint32]
    sdl.SDL_Init.restype = ctypes.c_int
    sdl.SDL_QuitSubSystem.argtypes = [ctypes.c_uint32]
    sdl.SDL_NumJoysticks.restype = ctypes.c_int
    sdl.SDL_IsGameController.argtypes = [ctypes.c_int]
    sdl.SDL_IsGameController.restype = ctypes.c_int
    sdl.SDL_GameControllerNameForIndex.argtypes = [ctypes.c_int]
    sdl.SDL_GameControllerNameForIndex.restype = ctypes.c_char_p
    sdl.SDL_JoystickNameForIndex.argtypes = [ctypes.c_int]
    sdl.SDL_JoystickNameForIndex.restype = ctypes.c_char_p

    class _Guid(ctypes.Structure):
        _fields_ = [("data", ctypes.c_uint8 * 16)]

    sdl.SDL_JoystickGetDeviceGUID.argtypes = [ctypes.c_int]
    sdl.SDL_JoystickGetDeviceGUID.restype = _Guid
    return sdl


def _guid_text(value) -> str:
    if isinstance(value, str):
        return value
    try:
        return "".join(f"{byte:02x}" for byte in value.data)
    except (AttributeError, TypeError):
        return str(value)


def list_pads(sdl_init: Callable | None = None) -> list[PadInfo]:
    """Return connected pads; an unavailable SDL means an empty list, never an error."""
    sdl = None
    initialised = False
    try:
        if sdl_init is None:
            sdl = _default_sdl()
            if sdl.SDL_Init(0x00002000) != 0:
                return []
            initialised = True
            count = int(sdl.SDL_NumJoysticks())
            pads: list[PadInfo] = []
            for index in range(count):
                is_controller = bool(sdl.SDL_IsGameController(index))
                raw = (sdl.SDL_GameControllerNameForIndex(index)
                       if is_controller else sdl.SDL_JoystickNameForIndex(index))
                name = raw.decode("utf-8", "replace") if raw else f"Controller {index}"
                guid = _guid_text(sdl.SDL_JoystickGetDeviceGUID(index))
                pads.append(PadInfo(index, name, guid, is_controller))
            return pads
        probe = sdl_init() if callable(sdl_init) else sdl_init
        count = probe.get_count() if hasattr(probe, "get_count") else probe.num_joysticks()
        pads = []
        for index in range(int(count)):
            is_controller = bool(probe.is_controller(index))
            name = probe.name(index)
            guid = _guid_text(probe.guid(index))
            pads.append(PadInfo(index, str(name), guid, is_controller))
        close = getattr(probe, "close", None)
        if callable(close):
            close()
        return pads
    except Exception:
        return []
    finally:
        if initialised and sdl is not None:
            try:
                sdl.SDL_QuitSubSystem(0x00002000)
            except Exception:
                pass


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class GestureCapture:
    def __init__(self, window_ms: int = 5000, debounce_ms: int = 120,
                 clock=time.monotonic):
        self.window_ms = int(window_ms)
        self.debounce_ms = int(debounce_ms)
        self.clock = clock
        self._start: float | None = None
        self._button: dict | None = None
        self._axis: dict | None = None
        self._seen_orders: set = set()
        self._presses: list[dict] = []
        self._done: Capture | None = None

    def _within(self, now: float) -> bool:
        return self._start is not None and (now - self._start) * 1000.0 <= self.window_ms

    def _capture(self, ok: bool, reason: str | None = None, final: bool = True) -> Capture:
        return Capture(
            ok=ok,
            sdl_button=self._button.get("name") if self._button else None,
            sdl_axis=self._axis.get("name") if self._axis else None,
            pad_guid=((self._button or {}).get("guid")
                      or (self._axis or {}).get("guid")),
            captured_at=_utc_now() if ok else None,
            window_ms=self.window_ms,
            presses=list(self._presses),
            reason=reason,
            final=final,
        )

    def _finish(self, ok: bool, reason: str | None = None) -> Capture:
        if self._done is None:
            self._done = self._capture(ok, reason)
        return self._done

    def _complete_if_ready(self, now: float) -> Capture | None:
        if self._button is not None and self._axis is not None:
            if self._within(now):
                return self._finish(True)
            return self._finish(
                False, "The buttons did not arrive inside the capture window.")
        return None

    def feed(self, event: dict) -> Capture | None:
        if self._done is not None or not isinstance(event, dict):
            return None
        kind = event.get("kind")
        if kind not in ("button", "axis"):
            return None
        name = event.get("name")
        if not name:
            return None
        now = self.clock()
        order = event.get("order")

        if kind == "button":
            if not event.get("value"):
                return None
            if order is not None and order in self._seen_orders:
                return None
            if self._button is not None:
                return None
            if self._start is None:
                self._start = now
            if not self._within(now):
                return self._finish(
                    False, "The button arrived after the capture window closed.")
            if order is not None:
                self._seen_orders.add(order)
            self._button = {key: event.get(key) for key in _TRIGGER_KEYS if key in event}
            self._presses.append(dict(self._button))
            return self._complete_if_ready(now)

        value = event.get("value")
        try:
            pressed = abs(float(value)) >= _AXIS_THRESHOLD
        except (TypeError, ValueError):
            pressed = False
        if not pressed or self._axis is not None:
            return None
        if self._start is None:
            self._start = now
        if not self._within(now):
            return self._finish(
                False, "The modifier arrived after the capture window closed.")
        self._axis = {key: event.get(key) for key in _TRIGGER_KEYS if key in event}
        self._presses.append(dict(self._axis))
        return self._complete_if_ready(now)

    def result(self) -> Capture:
        if self._done is not None:
            return self._done
        if self._button is not None and self._axis is not None:
            return self._finish(self._within(self.clock()))
        if self._start is not None and not self._within(self.clock()):
            reason = ("The modifier did not arrive inside the capture window."
                      if self._axis is None else
                      "The buttons did not arrive inside the capture window.")
            return self._finish(False, reason)
        return self._capture(False, "Wait for both the button and the modifier.", final=False)
