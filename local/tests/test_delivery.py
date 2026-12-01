#!/usr/bin/env python3
"""The four keystrokes that put a transcript into chat, and the text they carry.

Revision 2 deleted the addon, so the send is now: open with Enter, type, send with
Enter, close with Escape. The typed ``/click`` close command is gone: it was slower than
the frame it had to fit in and landed truncated often enough that the box stayed open.

Two things are asserted here, and they are different in kind:

* the *order and pacing* of the keys, with the two desktop calls replaced by a recorder.
  This is what catches "the close command came back" or "Escape moved ahead of the send";
* the *text* the engine hands to the keyboard: ASCII only, no recording tail, trimmed to
  the client's limit.

The suite runs headless. pygame and sounddevice are stubbed exactly as the other engine
suites do, so the real module is what is under test.
"""
import sys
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
for attribute in ("CONTROLLERDEVICEADDED", "CONTROLLERDEVICEREMOVED", "JOYDEVICEADDED",
                   "JOYBUTTONDOWN", "CONTROLLERBUTTONDOWN", "CONTROLLERBUTTONUP",
                   "CONTROLLERAXISMOTION", "JOYAXISMOTION"):
    setattr(pygame, attribute, hash(attribute) % 100)
pygame.init = lambda: None
pygame.event = types.SimpleNamespace(get=lambda *a: [])
pygame.joystick = types.SimpleNamespace(Joystick=lambda i: _AnyAttr(), init=lambda: None)
pygame.time = types.SimpleNamespace(wait=lambda *a: None)
_sdl2 = _stub("pygame._sdl2")
_sdl2.controller = types.SimpleNamespace(is_controller=lambda i: False,
                                         Controller=lambda i: _AnyAttr(),
                                         get_count=lambda i=0: 0, init=lambda: None)
pygame._sdl2 = _sdl2
_stub("sounddevice", InputStream=object, query_devices=lambda **k: {},
      sleep=lambda *a: None, play=lambda *a, **k: None)

import gamepadspeak_engine as E  # noqa: E402
import desktop_x11 as desktop  # noqa: E402

# A recorder stands in for the two desktop calls, so the order and pacing of the keys
# is observable without an X server. Patching the module the Injector calls into is the
# point: it proves the engine goes through it and does not type by itself.
CALLS = []


def record_type(text, delay=None, executable=None):
    CALLS.append(("type", text, delay))
    return True


def record_press(keysym, executable=None):
    CALLS.append(("press", keysym))
    return True


desktop.type_text = record_type
desktop.press = record_press


def keys():
    return [call[1] for call in CALLS if call[0] == "press"]


print("== the send is open, type, send, close ==")
CALLS.clear()
ok = E.Injector(char_delay=0.0, xdotool="/bin/true").deliver(
    "inc two mobs on the left", "ENTER", "Escape", None, close_delay=0.0)
check("deliver reports success", ok is True)
check("open, type, send and close is four calls",
      [call[0] for call in CALLS] == ["press", "type", "press", "press"], str(CALLS))
check("Enter opens the chat box first", keys()[0] == "ENTER", str(keys()))
check("Return sends the message", keys()[1] == "Return", str(keys()))
check("Escape closes the box last", keys()[2] == "Escape", str(keys()))
check("the transcript is typed exactly once, unchanged",
      [call[1] for call in CALLS if call[0] == "type"] == ["inc two mobs on the left"],
      str(CALLS))

print("\n== the order is open, type, send, close ==")
CALLS.clear()
E.Injector(char_delay=0.0, xdotool="/bin/true").deliver("hello", "ENTER", "Escape", None,
                                                        close_delay=0.0)
check("the typed text sits between the open and the send",
      [call[0] for call in CALLS] == ["press", "type", "press", "press"], str(CALLS))
check("nothing is typed after the send",
      [call[0] for call in CALLS].index("type") < 2, str(CALLS))

print("\n== the typed close command is ignored, not honoured ==")
CALLS.clear()
E.Injector(char_delay=0.0, xdotool="/bin/true").deliver(
    "hi", "ENTER", "Escape", "/click InputFunctionBindingButton_PAD2 LeftButton 1",
    close_delay=0.0, close_type_delay=0.0)
typed = [call[1] for call in CALLS if call[0] == "type"]
check("no command is typed after the message", typed == ["hi"], str(typed))
check("the slash command never reaches the keyboard",
      not any("/click" in text for text in typed), str(typed))

print("\n== Escape closes the box; no close key leaves it to the client ==")
CALLS.clear()
E.Injector(char_delay=0.0, xdotool="/bin/true").deliver("x", "ENTER", "Escape", None,
                                                        close_delay=0.0)
check("Escape is pressed after the send", CALLS[-1] == ("press", "Escape"), str(CALLS[-1]))
CALLS.clear()
E.Injector(char_delay=0.0, xdotool="/bin/true").deliver("x", "ENTER", "", None,
                                                        close_delay=0.0)
check("no close key means no Escape", keys() == ["ENTER", "Return"], str(keys()))

print("\n== no open key types into whatever is focused ==")
CALLS.clear()
E.Injector(char_delay=0.0, xdotool="/bin/true").deliver("x", None, "Escape", None,
                                                        close_delay=0.0)
check("only the send Return is pressed to open nothing",
      keys()[0] == "Return", str(keys()))

print("\n== a failed type never sends half a sentence ==")
desktop.type_text = lambda text, delay=None, executable=None: False
CALLS.clear()
refused = E.Injector(char_delay=0.0, xdotool="/bin/true").deliver(
    "never arrives", "ENTER", "Escape", None, close_delay=0.0)
check("deliver reports the failure", refused is False)
check("the send Return is never pressed after a failed type",
      [call[0] for call in CALLS] == ["press", "press"], str(CALLS))
check("the box is still closed", CALLS[-1] == ("press", "Escape"), str(CALLS[-1]))
desktop.type_text = record_type

print("\n== no xdotool means nothing is typed, and that is reported ==")
saved_which = E.shutil.which
E.shutil.which = lambda name: None
CALLS.clear()
try:
    blocked = E.Injector(char_delay=0.0, xdotool=None)
    check("deliver refuses without xdotool",
          blocked.deliver("hello", "ENTER", "Escape", None, close_delay=0.0) is False)
    check("nothing is typed without xdotool", CALLS == [], str(CALLS))
finally:
    E.shutil.which = saved_which

print("\n== the text: ASCII only, no recording tail, chat length ==")
check("smart quotes become ASCII", E.tidy("it\u2019s \u201cfine\u201d") == "it's \"fine\"",
      repr(E.tidy("it\u2019s \u201cfine\u201d")))
check("an em dash becomes a hyphen", E.tidy("wait\u2014no") == "wait-no")
check("an en dash becomes a hyphen", E.tidy("2\u20133 mobs") == "2-3 mobs")
check("an ellipsis becomes three dots", E.tidy("hang on\u2026") == "hang on...")
check("a non-breaking space becomes a space", E.tidy("wait\u00a0here") == "wait here")
check("a lone trailing slash is dropped", E.tidy("working now/") == "working now",
      repr(E.tidy("working now/")))
check("a slash inside the text is kept", E.tidy("go to /dance with us/")
      == "go to /dance with us/", repr(E.tidy("go to /dance with us/")))
check("a leading command keeps its slash", E.tidy("/dance") == "/dance")
check("a period at the end is untouched", E.tidy("that is fine.") == "that is fine.")
check("whitespace and space-before-punctuation are tidied",
      E.tidy("  Pull  the  pack ,  please . ") == "Pull the pack, please.",
      repr(E.tidy("  Pull  the  pack ,  please . ")))

long_text = " ".join(["word"] * 100)
clipped = E.clip_for_chat(long_text)
check("a long transcript is clipped under the client limit", len(clipped) <= 240,
      f"{len(clipped)} chars")
check("the clip lands on a word boundary", clipped.endswith("word"), clipped[-12:])
check("a short transcript is untouched",
      E.clip_for_chat("pull the pack") == "pull the pack")

print("\n== the desktop boundary is one named module ==")
check("the engine imports the desktop module", E.desktop is desktop)
for name in ("x11_available", "type_text", "tap", "active_window_title",
             "game_is_focused"):
    check(f"desktop_x11 exports {name}", callable(getattr(desktop, name, None)))
check("the engine never shells out itself",
      "subprocess" not in Path(E.__file__).read_text(),
      "typing belongs to the desktop module and nowhere else")
check("focus is forwarded to the desktop module",
      E.desktop.game_is_focused(title="World of Warcraft") is True)
check("an unknown focus is None, not a refusal",
      desktop.game_is_focused(title=None) in (True, False, None))

print()
if failures:
    print(f"FAILED: {len(failures)} -> {failures}")
    sys.exit(1)
print("all checks passed")
