#!/usr/bin/env python3
"""The logging guarantees: both streams reach the file, and rotation keeps it bounded.

Written because a "no beep, nothing happens" report was unanswerable from the GUI: the engine's
explanation went into a pipe and was thrown away, and nothing else was written at all.
"""
import io
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from gamepadspeak.core import applog, paths  # noqa: E402

failures = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}{(': ' + detail) if detail else ''}")
    if not ok:
        failures.append(name)


tmp = Path(tempfile.mkdtemp(prefix="gps-applog-"))
os.environ[paths.STATE_DIR_ENV] = str(tmp)

print("== one line reaches the log and the terminal ==")
target = applog.log_path("probe.log")
applog.append("probe.log", "hello from the engine")
check("the file exists", target.exists(), str(target))
check("the line is in it", "hello from the engine" in target.read_text(encoding="utf-8"))

print("\n== appending twice keeps both lines, in order ==")
applog.append("probe.log", "second line")
text = target.read_text(encoding="utf-8").splitlines()
check("two lines", text == ["hello from the engine", "second line"], str(text))

print("\n== a Tee writes to both destinations ==")
terminal_stream = io.StringIO()
handle = io.StringIO()
tee = applog.Tee(terminal_stream, handle)
tee.write("both places\n")
tee.flush()
check("the terminal got it", terminal_stream.getvalue() == "both places\n")
check("the file got it", handle.getvalue() == "both places\n")
check("write returns a length", tee.write("x") == 1)
check("a Tee never claims to be a tty", tee.isatty() is False)

print("\n== a broken destination does not raise ==")


class Angry:
    def write(self, text):
        raise OSError("disk gone")

    def flush(self):
        raise OSError("disk gone")


survivor = io.StringIO()
tee = applog.Tee(survivor, Angry())
try:
    tee.write("still here\n")
    tee.flush()
    check("logging cannot break a run", survivor.getvalue() == "still here\n")
except Exception as exc:  # noqa: BLE001
    check("logging cannot break a run", False, f"{type(exc).__name__}: {exc}")

print("\n== rotation keeps one previous file and bounds the current one ==")
big = paths.log_dir() / "big.log"
big.parent.mkdir(parents=True, exist_ok=True)
big.write_text("x" * (applog.MAX_BYTES + 10), encoding="utf-8")
applog.append("big.log", "after rotation")
rotated = big.with_suffix(".log.1")
check("the oversized file was moved aside", rotated.exists(), str(rotated))
check("the new file starts small", big.stat().st_size < 200, str(big.stat().st_size))
check("the newest line is in the new file", "after rotation" in big.read_text(encoding="utf-8"))

print("\n== the log directory is the one the UI reads ==")
# The state dir is redirectable for tests, so assert the relationship rather than the name.
check("engine and app logs share a directory",
      paths.log_dir().name == "logs" and paths.log_dir().parent == paths.state_dir(),
      f"{paths.log_dir()} under {paths.state_dir()}")

print()
if failures:
    print(f"FAILED: {len(failures)} -> {failures}")
    sys.exit(1)
print("all checks passed")
