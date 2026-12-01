"""Everything in the engine that is specific to one desktop: typing, and focus.

This module is the whole portability problem. Every other part of GamepadSpeak is
already portable, and it is worth saying so plainly:

* **Capture** is PortAudio through ``sounddevice``. It builds on Linux, macOS and
  Windows from the same code.
* **The pad** is SDL through ``pygame``, which is the same library on all three.
* **The speech service** is plain HTTP with ``urllib``.
* **The UI** is ``http.server`` and one HTML file.
* **The tray** is ``pystray``, which has a backend per platform.

Two calls are not portable, and no amount of abstraction makes them so:

1. :func:`type_text` types the transcript into whatever window has focus. Here that is
   ``xdotool``, i.e. X11 and XWayland only. On Windows it would be ``SendInput`` with
   ``KEYEVENTF_UNICODE``. There is no portable way to synthesise input into another
   application's window, and no library that hides the difference because each platform
   injects at a different level of the input stack.
2. :func:`active_window_title` answers "is the game focused", which decides whether
   typing is safe at all. This is the guard that stops a half-typed sentence landing in
   somebody's browser. Here it is ``xdotool getactivewindow getwindowname``, which needs
   a window manager that reports the property; on Windows it is ``GetForegroundWindow``
   plus ``GetWindowTextW``.

A port is therefore **this file replaced**, not the engine forked. Keep the four public
names, keep their contracts, and nothing else in the engine needs to change:

    x11_available() -> bool
    type_text(text, delay) -> bool
    tap(keysym, hold) -> None
    active_window_title() -> str | None
    game_is_focused() -> bool | None

``tap`` is the one addition: the engine needs press and release separated by more than a
frame, because the client coalesces a zero-length tap into nothing. On another platform
that is the same operation with different primitives, so it stays here rather than being
rebuilt out of ``type_text`` by the caller.

Nothing above this module knows it is on X11.
"""
from __future__ import annotations

import platform
import shutil
import subprocess
import time

# A press and release inside one frame is coalesced by the client and the key does
# nothing at all, which shows up as "the chat box never opened" at random.
ENTER_HOLD = 0.012

# xdotool holds the keysym table; a character it has no keysym for is dropped silently.
# Callers fold to ASCII before asking, and this is the delay that keeps the client's
# input frame from dropping the rest.
CHAR_DELAY = 0.002

# The keysym names this engine asks for, spelled once. ``Return`` and ``Escape`` are
# X11 names; a port keeps this table and maps it to its own virtual-key codes.
KEYS = {"enter": "Return", "escape": "Escape"}


def x11_available() -> bool:
    """True when this machine can be typed into at all."""
    if platform.system() != "Linux":
        return False
    return shutil.which("xdotool") is not None


def _run(executable: str, *arguments: str, timeout: float = 10.0):
    """One xdotool call. Never raises: a missing binary is an answer, not a crash."""
    try:
        return subprocess.run([executable, *arguments], capture_output=True,
                              timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return None


def type_text(text: str, delay: float = CHAR_DELAY,
              executable: str | None = None) -> bool:
    """Type *text* into the focused window. False means nothing was typed.

    ``xdotool type`` with an explicit per-character delay, rather than one keysym press
    per character: the client consumes keystrokes once per frame, and anything faster
    arrives as a hole in the middle of a word that nobody can correct after sending.
    """
    if not text:
        return True
    program = executable or shutil.which("xdotool")
    if not program:
        return False
    milliseconds = max(1, int(delay * 1000))
    done = _run(program, "type", "--clearmodifiers", "--delay", str(milliseconds), "--",
                text, timeout=max(10.0, len(text) * (delay + 0.05)))
    return done is not None and done.returncode == 0


#: Names a person writes versus names X knows. xdotool works in keysyms, so "ENTER" is not
#: a key: it prints "(symbol) No such key name 'ENTER'. Ignoring it." and **exits 0**. The
#: engine believed it had opened the chat box, typed into the game world instead, and the
#: first letter fired a keybind - "There is nothing to attack" in red. Escape happened to be
#: spelled correctly, which is why closing worked once the box was open by hand.
_KEYSYMS = {
    "ENTER": "Return",
    "RETURN": "Return",
    "ESC": "Escape",
    "ESCAPE": "Escape",
    "TAB": "Tab",
    "SPACE": "space",
    "BACKSPACE": "BackSpace",
    "DELETE": "Delete",
    "INSERT": "Insert",
    "HOME": "Home",
    "END": "End",
    "PAGEUP": "Prior",
    "PAGEDOWN": "Next",
    "UP": "Up",
    "DOWN": "Down",
    "LEFT": "Left",
    "RIGHT": "Right",
}


def keysym_name(name: str) -> str:
    """The name xdotool will actually accept for *name*."""
    if not name:
        return name
    candidate = _KEYSYMS.get(name.strip().upper())
    return candidate or (name.strip() if len(name.strip()) > 1 else name)


def tap(keysym: str, hold: float = ENTER_HOLD, executable: str | None = None) -> bool:
    """Press *keysym*, hold it past a frame, release it.

    ``keydown`` then ``keyup`` with a sleep between, not ``xdotool key``: the paired
    form sends both events in one flush and the game reads them as no press at all.
    """
    program = executable or shutil.which("xdotool")
    if not program:
        return False
    name = keysym_name(keysym)
    down = _run(program, "keydown", "--clearmodifiers", name)
    time.sleep(hold)
    up = _run(program, "keyup", "--clearmodifiers", name)
    # xdotool exits 0 even when it ignored an unknown key name, so the message is the only
    # signal that the press never happened.
    for done in (down, up):
        if done is None:
            return False
        if done.returncode != 0 or b"No such key name" in (done.stderr or b""):
            return False
    return True


def press(keysym: str, executable: str | None = None) -> bool:
    """A whole press and release with the engine's frame gap."""
    return tap(keysym, ENTER_HOLD, executable)


def active_window_title(executable: str | None = None) -> str | None:
    """The focused window's title, or None when it cannot be known.

    None is deliberately not "the wrong window": the caller treats an unknown focus as
    permission, because xdotool is missing on every non-X11 session and refusing to type
    there would make the tool useless rather than safe.
    """
    program = executable or shutil.which("xdotool")
    if not program:
        return None
    done = _run(program, "getactivewindow", "getwindowname", timeout=2.0)
    if done is None or done.returncode != 0:
        return None
    return done.stdout.decode("utf-8", "replace").strip() or None


def game_is_focused(title: str | None = None) -> bool | None:
    """Whether the game owns the keyboard right now. None means it cannot be known."""
    name = active_window_title() if title is None else title
    if name is None:
        return None
    lowered = name.lower()
    return "warcraft" in lowered or lowered.startswith("wow") or "blizzard" in lowered
