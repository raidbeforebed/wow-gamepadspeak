#!/usr/bin/env python3
"""The trigger decision: which presses fire, and which belong to the game.

Synthetic pygame events are pushed through the same pump the engine uses, so this
exercises the matching rule itself rather than a copy of it. Three faults are pinned
here, each of which produced a real bug report:

1. **a modifier that latched.** A trigger axis held when the controller disconnects
   never sends its release, so every later press looks like a complete combination.
2. **the debounce charged to a rejected press.** A correct combination that immediately
   followed a bare press was swallowed, because the rejected press had already spent the
   250 ms.
3. **an axis trigger that re-fired.** SDL reports every value a trigger passes through,
   so firing on "past the threshold" restarted the recording dozens of times per pull.

There is also one rule that is about the addon's absence: a button is named in SDL's
namespace and nothing translates a PAD* name into an SDL index. The config stores SDL
names, and a PAD name is rejected with a sentence instead.
"""
import sys
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "helper"))

failures = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}{(': ' + detail) if detail else ''}")
    if not ok:
        failures.append(name)


# --- a controllable pygame event queue --------------------------------------
class _Ev:
    def __init__(self, type, **keyword):
        self.type = type
        for key, value in keyword.items():
            setattr(self, key, value)


class _AnyAttr:
    def __getattr__(self, item):
        return object()


QUEUE = []


def _drain(*_args):
    out = list(QUEUE)
    QUEUE.clear()
    return out


pygame = types.ModuleType("pygame")
pygame.version = types.SimpleNamespace(ver="stub")
pygame.get_sdl_version = lambda: (2, 30, 0)
pygame.CONTROLLERDEVICEADDED = 1
pygame.CONTROLLERDEVICEREMOVED = 2
pygame.JOYDEVICEADDED = 3
pygame.JOYBUTTONDOWN = 4
pygame.CONTROLLERBUTTONDOWN = 5
pygame.CONTROLLERBUTTONUP = 6
pygame.CONTROLLERAXISMOTION = 7
pygame.JOYAXISMOTION = 8
pygame.init = lambda: None
pygame.event = types.SimpleNamespace(get=_drain)
pygame.joystick = types.SimpleNamespace(Joystick=lambda i: _AnyAttr(), init=lambda: None)
pygame.time = types.SimpleNamespace(wait=lambda *a: None)
_sdl2 = types.ModuleType("pygame._sdl2")
_sdl2.controller = types.SimpleNamespace(is_controller=lambda i: False,
                                         Controller=lambda i: _AnyAttr(),
                                         get_count=lambda: 0, init=lambda: None)
pygame._sdl2 = _sdl2
sys.modules["pygame"] = pygame
sys.modules["pygame._sdl2"] = _sdl2
sys.modules["sounddevice"] = types.SimpleNamespace(InputStream=object,
                                                   query_devices=lambda **k: {},
                                                   sleep=lambda *a: None,
                                                   play=lambda *a, **k: None)

import gamepadspeak_engine as E  # noqa: E402

A = E.SDL_BUTTONS["A"]
X = E.SDL_BUTTONS["X"]
RB = E.SDL_BUTTONS["RIGHTSHOULDER"]
START = E.SDL_BUTTONS["START"]
BACK = E.SDL_BUTTONS["BACK"]
LT = E.SDL_AXES["TRIGGERLEFT"]
RT = E.SDL_AXES["TRIGGERRIGHT"]


def watcher(button=None, axis=None, raw=None, modifier=None):
    fired = []
    instance = E.ControllerWatcher(lambda: fired.append(1))
    instance.set_binding(E.Binding(sdl_button=button, sdl_axis=axis, raw_button=raw),
                         modifier)
    instance._last_press = time.monotonic() - 10.0
    return instance, fired


def press_button(w, button):
    QUEUE.append(_Ev(pygame.CONTROLLERBUTTONDOWN, button=button))
    w.pump()


def release_button(w, button):
    QUEUE.append(_Ev(pygame.CONTROLLERBUTTONUP, button=button))
    w.pump()


def axis(w, which, value):
    QUEUE.append(_Ev(pygame.CONTROLLERAXISMOTION, axis=which, value=value))
    w.pump()


print("== the binding names are SDL's, and a PAD name is refused with a sentence ==")
try:
    E.ControllerWatcher(lambda: None).set_binding(E.Binding(sdl_button="PADFORWARD"))
    check("a PAD name is rejected", False, "no exception")
except ValueError as exc:
    check("a PAD name is rejected", "SDL" in str(exc), str(exc)[:70])
check("the config's TRIGGER_RIGHT is the SDL TRIGGERRIGHT axis",
      E.parse_axis_name("TRIGGER_RIGHT") == "TRIGGERRIGHT")
check("TRIGGERRIGHT is accepted as itself",
      E.parse_axis_name("TRIGGERRIGHT") == "TRIGGERRIGHT")
check("a lowercase name is normalised", E.parse_axis_name("trigger_right") == "TRIGGERRIGHT")
check("no modifier is None", E.parse_axis_name(None) is None)
check("an unknown axis name is None rather than a guess", E.parse_axis_name("BANANA") is None)

print("\n== no combination: the bare button fires ==")
w, fired = watcher(button="A")
press_button(w, A)
check("A alone fires", len(fired) == 1 and not w.combo_fired, f"{len(fired)} fired")

print("\n== a modifier axis gates the trigger ==")
w, fired = watcher(button="A", modifier="TRIGGERRIGHT")
press_button(w, A)
check("A without RT does not fire", len(fired) == 0, f"{len(fired)} fired")
release_button(w, A)
axis(w, RT, 32767)
press_button(w, A)
check("RT held then A fires straight after a rejected press", len(fired) == 1,
      f"{len(fired)} fired")
check("it is marked as a combination", w.combo_fired is True)
release_button(w, A)
axis(w, RT, 0)
press_button(w, A)
check("after releasing RT, A alone is ignored again", len(fired) == 1, f"{len(fired)} fired")

print("\n== a modifier below the threshold is not held ==")
w, fired = watcher(button="A", modifier="TRIGGERRIGHT")
axis(w, RT, 16000)          # exactly the threshold is not past it
press_button(w, A)
check("an axis exactly at the threshold is not pressed", len(fired) == 0, f"{len(fired)}")
axis(w, RT, 16001)
press_button(w, A)
check("one step past the threshold is pressed", len(fired) == 1, f"{len(fired)}")

print("\n== the trigger itself can be an axis, and fires once per pull ==")
w, fired = watcher(axis="TRIGGERRIGHT", modifier="TRIGGERLEFT")
axis(w, RT, 32767)
check("the right trigger alone does not fire", len(fired) == 0, f"{len(fired)} fired")
axis(w, RT, 0)
axis(w, LT, 32767)
w._last_press = time.monotonic() - 10.0
for value in (20000, 24000, 28000, 32000):
    axis(w, RT, value)
check("a held trigger fires once, not once per motion event", len(fired) == 1,
      f"{len(fired)} fired")
axis(w, RT, 0)
w._last_press = time.monotonic() - 10.0
axis(w, RT, 32767)
check("releasing and pulling again fires again", len(fired) == 2, f"{len(fired)} fired")

print("\n== a stuck modifier is cleared when the controller goes away ==")
w, fired = watcher(button="A", modifier="TRIGGERRIGHT")
axis(w, RT, 32767)
press_button(w, X)                      # a held button, for good measure
QUEUE.append(_Ev(pygame.CONTROLLERDEVICEREMOVED, instance_id=1))
w.pump()
check("no held axis survives a disconnect", not w._held_axes, str(w._held_axes))
check("no held button survives a disconnect", not w._held_buttons, str(w._held_buttons))
w._last_press = time.monotonic() - 10.0
press_button(w, A)
check("after the pad returns, the trigger alone does not fire", len(fired) == 0,
      f"{len(fired)} fired: a latched axis would make every press a combination")

print("\n== the debounce applies only to accepted presses ==")
w, fired = watcher(button="A")
press_button(w, A)
press_button(w, A)
check("two presses inside 250 ms count once", len(fired) == 1, f"{len(fired)} fired")

print("\n== a raw hardware index, for pads whose SDL mapping disagrees ==")
w, fired = watcher(button="START", raw=6, modifier="TRIGGERRIGHT")
axis(w, RT, 32767)
QUEUE.append(_Ev(pygame.CONTROLLERBUTTONDOWN, button=BACK))
w.pump()
check("the SDL-named button no longer fires when a raw index is set", len(fired) == 0,
      f"{len(fired)} fired")
QUEUE.append(_Ev(pygame.JOYBUTTONDOWN, button=6))
w.pump()
check("raw index 6 fires with RT held", len(fired) == 1, f"{len(fired)} fired")

print("\n== a capture answers with SDL names, and never starts a recording ==")
w, fired = watcher(button="A")
capture = w.begin_capture(500)
fed_button = E.capture_input(_Ev(pygame.CONTROLLERBUTTONDOWN, button=START), "guid-1")
fed_axis = E.capture_input(_Ev(pygame.CONTROLLERAXISMOTION, axis=RT, value=30000), "guid-1")
check("a button is named in SDL's namespace", fed_button["name"] == "START", str(fed_button))
check("an axis is named in SDL's namespace", fed_axis["name"] == "TRIGGERRIGHT",
      str(fed_axis))
check("the capture carries the pad GUID", fed_button["guid"] == "guid-1")
check("a stick movement is not a capture input",
      E.capture_input(_Ev(pygame.CONTROLLERAXISMOTION, axis=E.SDL_AXES["LEFTX"],
                          value=12000), "guid-1") is None)
result = capture.feed(fed_button)
check("one press is not a complete gesture", result is None)
result = capture.feed(fed_axis)
check("button then axis completes the capture", result is not None and result.ok,
      str(result))
check("a capture started no recording", len(fired) == 0, f"{len(fired)} fired")

print("\n== --probe names what the pad sends ==")
import contextlib  # noqa: E402
import io  # noqa: E402

QUEUE.append(_Ev(pygame.CONTROLLERAXISMOTION, axis=RT, value=32767))
QUEUE.append(_Ev(pygame.CONTROLLERBUTTONDOWN, button=START))
buffer = io.StringIO()
with contextlib.redirect_stdout(buffer):
    E.run_probe(types.SimpleNamespace(probe_seconds=0.05, probe_verbose=False))
out = buffer.getvalue()
check("probe reports the right trigger by name", "TRIGGERRIGHT" in out,
      str([line.strip() for line in out.splitlines() if "AXIS" in line][:2]))
check("probe names a button press", "START" in out,
      str([line.strip() for line in out.splitlines() if "BUTTON" in line][:2]))
check("probe survives to the end", "Probe finished" in out)

print()
if failures:
    print(f"FAILED: {len(failures)} -> {failures}")
    sys.exit(1)
print("all checks passed")
