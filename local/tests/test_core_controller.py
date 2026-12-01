#!/usr/bin/env python3
"""Controller discovery and the deterministic gesture-capture state machine."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from gamepadspeak.core import controller  # noqa: E402

failures = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}{(': ' + detail) if detail else ''}")
    if not ok:
        failures.append(name)


class Clock:
    def __init__(self):
        self.value = 100.0

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


class Probe:
    def __init__(self):
        self.closed = False

    def get_count(self):
        return 2

    def is_controller(self, index):
        return index == 1

    def name(self, index):
        return "Pad One" if index == 1 else "Raw Joystick"

    def guid(self, index):
        return f"guid-{index}"

    def close(self):
        self.closed = True


probe = Probe()
pads = controller.list_pads(probe)
check("discovery returns every device", len(pads) == 2)
check("discovery keeps the controller flag", [p.is_controller for p in pads] == [False, True])
check("discovery records names", pads[1].name == "Pad One")
check("discovery records GUIDs", pads[1].guid == "guid-1")
check("discovery closes the probe", probe.closed is True)
check("a broken SDL means no pads",
      controller.list_pads(lambda: (_ for _ in ()).throw(RuntimeError("no SDL"))) == [])

button = {"kind": "button", "name": "START", "value": 1, "order": 0, "guid": "abc"}
axis = {"kind": "axis", "name": "TRIGGER_RIGHT", "value": 32767, "guid": "abc"}

clock = Clock()
capture = controller.GestureCapture(clock=clock)
check("the first press does not complete the gesture", capture.feed(button) is None)
result = capture.feed(axis)
check("either order completes the gesture", result is not None and result.ok is True)
check("the semantic button is retained", result.sdl_button == "START")
check("the semantic axis is retained", result.sdl_axis == "TRIGGER_RIGHT")
check("the pad GUID is retained", result.pad_guid == "abc")
check("the captured time is UTC", result.captured_at.endswith("Z"))
check("the result has no device index",
      all("index" not in press for press in result.presses))
check("to_config merges into trigger and modifier",
      result.to_config() == {
          "trigger": {"sdl_button": "START", "pad_guid": "abc",
                      "captured_at": result.captured_at},
          "modifier": {"sdl_axis": "TRIGGER_RIGHT"}})
check("a completed capture ignores later input", capture.feed(axis) is None)

clock = Clock()
capture = controller.GestureCapture(clock=clock)
check("axis can come first", capture.feed(axis) is None)
check("a later button completes an axis-first gesture",
      capture.feed(button).ok is True)

clock = Clock()
capture = controller.GestureCapture(clock=clock)
capture.feed(button)
repeat = dict(button, value=1)
check("key repeat does not complete or retrigger", capture.feed(repeat) is None)
check("the repeated press is not recorded twice", len(capture.result().presses) == 1)

clock = Clock()
capture = controller.GestureCapture(clock=clock)
alias = dict(button, name="CONTROLLER_BUTTON_START", order=None)
capture.feed(button)
check("one physical button under two names does not double-fire",
      capture.feed(alias) is None)
result = capture.feed(axis)
check("the alias gesture completes once", result.ok is True)
check("the first name wins", result.sdl_button == "START")
check("only two presses are recorded", len(result.presses) == 2)

clock = Clock()
capture = controller.GestureCapture(window_ms=500, clock=clock)
capture.feed(button)
clock.advance(0.6)
late = capture.feed(axis)
check("a modifier later than the window does not trigger", late.ok is False)
check("the late capture is explained", bool(late.reason))
check("a failed capture produces no config", late.to_config() == {})

clock = Clock()
capture = controller.GestureCapture(clock=clock)
partial = capture.result()
check("an idle capture is not a success", partial.ok is False)
check("an idle capture is explained", bool(partial.reason))

clock = Clock()
capture = controller.GestureCapture(clock=clock)
capture.feed({"kind": "button", "name": "A", "value": 0, "order": 1, "guid": "g"})
check("a release is not a press", capture.feed(axis) is None)
check("an axis alone does not complete", capture.result().ok is False)
check("unknown event kinds are ignored",
      controller.GestureCapture(clock=Clock()).feed({"kind": "hat", "name": "UP"}) is None)

print("\n== half a gesture is not a failure ==")
# The engine publishes a capture only when it is final. "Waiting for the modifier" used to
# come back as ok=False with no way to tell it apart from a real refusal, so the engine
# announced a failure one second into a five second window.
clock = Clock()
capture = controller.GestureCapture(window_ms=5000, clock=clock)
capture.feed({"kind": "button", "name": "BACK", "value": 1, "order": 1, "guid": "g"})
half = capture.result()
check("a half-finished gesture is not ok", half.ok is False)
check("a half-finished gesture is not final", half.final is False, str(half.final))

clock.advance(5.1)
expired = capture.result()
check("once the window closes it is final", expired.final is True, str(expired.final))
check("and it explains itself", bool(expired.reason), str(expired.reason))

clock = Clock()
capture = controller.GestureCapture(window_ms=5000, clock=clock)
capture.feed({"kind": "button", "name": "BACK", "value": 1, "order": 1, "guid": "g"})
clock.advance(0.8)
axis = {"kind": "axis", "name": "TRIGGER_RIGHT", "value": 32767, "order": 2, "guid": "g"}
done = capture.feed(axis)
check("a modifier arriving later still completes, inside the window", done is not None and done.ok is True)
check("a completed capture is final", done is not None and done.final is True)

print()
if failures:
    print(f"FAILED: {len(failures)} -> {failures}")
    sys.exit(1)
print("all checks passed")
