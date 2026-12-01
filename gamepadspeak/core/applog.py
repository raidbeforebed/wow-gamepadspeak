"""One place where the app's own words end up.

Why this exists
---------------
A bug report of the form "no beep, nothing happens" was unanswerable from the GUI. The engine
prints exactly the lines that would have explained it - "Watching raw joystick button 6",
"Combination held; recording", "Trigger pressed without the full combination held" - and the
supervisor parsed its stdout as JSON lines, discarding everything that was not one. The only
copy of that reasoning was the terminal of whoever happened to run the CLI by hand.

So every process in the app now appends to one directory, and the Logs screen already reads
it: ``$XDG_STATE_HOME/gamepadspeak/logs``.

    app.log     what the UI process printed (stdout and stderr)
    engine.log  the engine's human-readable output, plus anything it printed while dying
    window.log  the window's stderr, where WebKit complains

Files are rotated at a few megabytes rather than growing without limit, because a session left
running for a week must not fill a disk, and the interesting part of a log is nearly always
its end.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

MAX_BYTES = 4 * 1024 * 1024


def _rotate(path: Path) -> None:
    """Keep one previous file. Cheap, and enough to survive a restart mid-investigation."""
    try:
        if path.exists() and path.stat().st_size > MAX_BYTES:
            backup = path.with_suffix(path.suffix + ".1")
            backup.unlink(missing_ok=True)
            path.rename(backup)
    except OSError:
        pass


class Tee:
    """A stream that writes to the terminal and to a file.

    Only the handful of attributes Python's own machinery touches are forwarded: an object
    that pretends to be a file more completely than this tends to break something subtle.
    """

    def __init__(self, stream, handle):
        self._stream = stream
        self._handle = handle

    def write(self, text):
        try:
            self._stream.write(text)
        except (OSError, ValueError):
            pass
        try:
            self._handle.write(text)
            self._handle.flush()
        except (OSError, ValueError):
            pass
        return len(text)

    def flush(self):
        for target in (self._stream, self._handle):
            try:
                target.flush()
            except (OSError, ValueError):
                pass

    def isatty(self):
        return False

    @property
    def encoding(self):
        return getattr(self._stream, "encoding", "utf-8")

    def fileno(self):
        return self._stream.fileno()


def append(name: str, line: str) -> None:
    """Append one line to a named log. Never raises: logging must not be able to break a run."""
    text = line if line.endswith("\n") else line + "\n"
    for path in all_paths(name):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            _rotate(path)
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(text)
        except OSError:
            continue


def mirror_dir() -> Path | None:
    """A second place the logs are written, when this machine has a shared folder.

    The person using this app should never have to copy a file to get help. If a directory
    called ``Agent_Fast`` sits in the home directory (this machine's shared NVMe, mounted on
    the development host too), the logs are mirrored there, and whoever is debugging can read
    them while the app is still running. It is a plain directory copy: no upload, no account,
    nothing leaves the machine.
    """
    override = os.environ.get("GAMEPADSPEAK_LOG_MIRROR")
    if override == "off":
        return None
    candidate = Path(override) if override else Path.home() / "Agent_Fast" / "gamepadspeak-logs"
    try:
        if candidate.parent.exists():
            candidate.mkdir(parents=True, exist_ok=True)
            return candidate
    except OSError:
        return None
    return None


def log_path(name: str) -> Path:
    from . import paths  # imported here so this module stays free of import cycles

    override = os.environ.get("GAMEPADSPEAK_LOG_DIR")
    base = Path(override) if override else paths.log_dir()
    return base / name


def all_paths(name: str) -> list[Path]:
    """Every file that receives this log: the real one, and the mirror if there is one."""
    targets = [log_path(name)]
    mirror = mirror_dir()
    if mirror is not None:
        targets.append(mirror / name)
    return targets


def start_app_log(path: str | os.PathLike | None = None) -> Path:
    """Begin mirroring this process's stdout and stderr into app.log. Returns its path.

    Every destination gets a handle, so the mirror stays as live as the original.
    """
    if path:
        targets = [Path(path)]
    else:
        targets = all_paths("app.log")
    handles = []
    for target in targets:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            _rotate(target)
            handles.append(open(target, "a", encoding="utf-8", buffering=1))
        except OSError:
            continue
    stream_stdout, stream_stderr = sys.stdout, sys.stderr
    for handle in handles:
        stream_stdout, stream_stderr = Tee(stream_stdout, handle), Tee(stream_stderr, handle)
    sys.stdout, sys.stderr = stream_stdout, stream_stderr
    return targets[0]
