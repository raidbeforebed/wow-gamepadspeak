#!/usr/bin/env python3
"""The typing layer, without a desktop.

The bug this exists for: the engine asked xdotool for "ENTER". xdotool works in keysyms,
printed "(symbol) No such key name 'ENTER'. Ignoring it." and **exited 0**. The engine believed
the chat box was open, typed into the game world, and the first letter fired a keybind - the
player saw "There is nothing to attack" in red. Escape was spelled correctly, which is why
closing worked and opening did not.
"""
import os
import stat
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "helper"))

import desktop_x11 as desktop  # noqa: E402

failures = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}{(': ' + detail) if detail else ''}")
    if not ok:
        failures.append(name)


print("== the names a person writes become names X knows ==")
for given, expected in [
    ("ENTER", "Return"), ("enter", "Return"), ("RETURN", "Return"),
    ("ESCAPE", "Escape"), ("esc", "Escape"),
    ("TAB", "Tab"), ("SPACE", "space"), ("BACKSPACE", "BackSpace"),
    ("PAGEDOWN", "Next"), ("UP", "Up"),
]:
    check(f"{given} -> {expected}", desktop.keysym_name(given) == expected,
          desktop.keysym_name(given))

check("a real keysym is left alone", desktop.keysym_name("Return") == "Return")
check("a single character is left alone", desktop.keysym_name("a") == "a",
      desktop.keysym_name("a"))
check("an unknown word is passed through to be judged by xdotool",
      desktop.keysym_name("F13") == "F13", desktop.keysym_name("F13"))

print("\n== an ignored key name is a failure, not a success ==")
# A stand-in xdotool that behaves exactly like the real one when the name is unknown:
# it says so on stderr and exits 0.
tmp = Path(tempfile.mkdtemp(prefix="gps-xdo-"))
liar = tmp / "xdotool"
liar.write_text('#!/bin/sh\necho "(symbol) No such key name \'ENTER\'. Ignoring it." >&2\nexit 0\n',
                encoding="utf-8")
liar.chmod(liar.stat().st_mode | stat.S_IEXEC)
check("a press that was ignored reports failure", desktop.press("ENTER", str(liar)) is False)

polite = tmp / "xdotool-ok"
polite.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
polite.chmod(polite.stat().st_mode | stat.S_IEXEC)
check("a press that really happened reports success", desktop.press("ENTER", str(polite)) is True)

missing = tmp / "does-not-exist"
check("a missing xdotool reports failure", desktop.press("ENTER", str(missing)) is False)

print()
if failures:
    print(f"FAILED: {len(failures)} -> {failures}")
    sys.exit(1)
print("all checks passed")
