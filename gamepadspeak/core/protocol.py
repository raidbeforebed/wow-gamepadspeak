"""The JSONL worker protocol: what the helper puts on stdout and accepts on stdin.

The helper is spawned by ``gamepadspeak.core.supervisor`` and, in a real install, by the
UI behind it.  That supervisor never derives state from a human log line, so the helper
has to say what it is doing in a machine-readable form.  The wire format is one JSON
object per line in both directions:

    out  {"v":1,"event":"starting",...}
    out  {"v":1,"event":"ready","pid":<int>,...}
    out  {"v":1,"event":"heartbeat","ts":<float>,...}
    out  {"v":1,"event":"recording"|"transcribing"|"inserting"|"sent",...}
    out  {"v":1,"event":"error","message":"...","detail":{"fatal":true|false}}
    out  {"v":1,"event":"pad_captured","capture":{...}}
    in   {"v":1,"cmd":"shutdown"}
    in   {"v":1,"cmd":"cancel","request_id":N}
    in   {"v":1,"cmd":"capture_start","window_ms":500}
    in   {"v":1,"cmd":"cancel_capture"}

Every event carries ``v``, ``event``, ``request_id``, ``config_revision`` and ``ts``.
``local/tests/fixtures/worker_stub.py`` implements the same format and is what the
supervisor's tests drive, so this module and that stub are the two halves of one
contract: change one and the other must change with it.

Two rules this module exists to enforce:

* ``--events`` off means the human output is byte for byte what it always was.  The
  emitter is only constructed when the flag is given.
* Nothing is ever written to stdout except whole lines, and every line is flushed, so a
  supervisor blocking on a read is never left waiting for a partial object.
"""
from __future__ import annotations

import json
import os
import queue
import sys
import threading
import time
from typing import Any, Callable, TextIO

V = 1

# Kept in step with ``gamepadspeak.core.supervisor.KNOWN_EVENTS``; the supervisor drops
# an event it does not know, so a name that drifts here is silently lost.
EVENTS = (
    "starting", "ready", "recording", "transcribing", "inserting", "sent",
    "error", "heartbeat", "pad_captured", "cancelled",
)

# Exit code for a start-up fault the user has to fix in the configuration.  The
# supervisor treats a fatal error as "show this", never as "restart it".
FATAL_EXIT_CODE = 3


def event_line(event: str, request_id: int | None = None, config_revision: int = 1,
               **fields: Any) -> str:
    """One event, serialised exactly as the supervisor and the stub parse it."""
    message: dict[str, Any] = {
        "v": V,
        "event": event,
        "request_id": request_id,
        "config_revision": int(config_revision),
        "ts": round(time.time(), 6),
    }
    message.update(fields)
    return json.dumps(message, separators=(",", ":"), default=str)


class Emitter:
    """Writes protocol events, and optionally mirrors them as human log lines.

    ``stream`` is the protocol stream (the helper's real stdout).  ``human`` is where
    the familiar ``[HH:MM:SS] text`` lines go; when it is not stdout it defaults to
    stderr, which keeps the machine-readable stream parseable while a person watching
    the terminal still sees something.  A caller that passes ``human=stdout`` asks for
    both on one stream, which is what the stub's ``noise`` option exercises.

    Nothing in here raises: a closed pipe means the supervisor is gone, and the helper
    must then just keep working without a listener.
    """

    def __init__(self, stream: TextIO | None = None, human: TextIO | None = None,
                 config_revision: int = 1):
        self.stream = sys.stdout if stream is None else stream
        self.human: TextIO | None = human
        self.config_revision = int(config_revision)
        self._lock = threading.Lock()

    def _write(self, text: str, stream: TextIO | None) -> None:
        if stream is None:
            return
        try:
            stream.write(text)
            stream.flush()
        except (OSError, ValueError):
            pass

    def emit(self, event: str, request_id: int | None = None, **fields: Any) -> None:
        if event not in EVENTS:
            raise ValueError(f"{event!r} is not a protocol event")
        revision = fields.pop("config_revision", self.config_revision)
        line = event_line(event, request_id, int(revision), **fields)
        # One lock around write+flush keeps two threads' events from interleaving
        # inside a line.
        with self._lock:
            self._write(line + "\n", self.stream)

    def log(self, text: str) -> None:
        """The human line, on the human stream when there is one."""
        if self.human is not None:
            self._write(f"[{time.strftime('%H:%M:%S')}] {text}\n", self.human)

    def set_revision(self, revision: int) -> None:
        self.config_revision = int(revision)


class CommandReader:
    """Parses the supervisor's commands off stdin on a background thread.

    Recognised commands are handed to ``handler(command_name, payload)``; anything else,
    or a line that is not JSON, is ignored so a stray human line on stdin cannot kill
    the helper.  ``capture_start``/``cancel_capture`` are also queued on ``captures``
    because the controller watcher is polled from the main thread and the UI's capture
    window has to be noticed there.
    """

    def __init__(self, handler: Callable[[str, dict], None],
                 stream: TextIO | None = None):
        self.handler = handler
        self.stream = sys.stdin if stream is None else stream
        self.captures: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None

    def start(self) -> "CommandReader":
        self._thread = threading.Thread(target=self._loop, daemon=True, name="protocol-in")
        self._thread.start()
        return self

    def _loop(self) -> None:
        try:
            for line in self.stream:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    message = json.loads(stripped)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                name = message.get("cmd")
                if not isinstance(name, str):
                    continue
                if name in ("capture_start", "cancel_capture"):
                    self.captures.put(message)
                try:
                    self.handler(name, message)
                except Exception:  # a command must never take the helper down
                    continue
        except (OSError, ValueError):
            return
