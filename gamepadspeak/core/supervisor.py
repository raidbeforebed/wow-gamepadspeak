"""Helper lifecycle over the JSONL worker protocol.

The current helper still prints human log lines only. This module therefore defines
the protocol from ``local/tests/fixtures/worker_stub.py`` as the boundary and never
derives state from a log line. A helper that does not speak it is reported as starting
and then stalled; it is never reported healthy just because its PID exists.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping, Sequence

from . import applog, paths

V = 1
KNOWN_EVENTS = {
    "starting", "ready", "recording", "transcribing", "inserting", "sent",
    "error", "heartbeat", "pad_captured", "cancelled",
}
_ACTIVE_EVENTS = {"recording", "transcribing", "inserting"}
DEAD_STATES = ("stalled", "failed", "stopped")


class SupervisorError(Exception):
    pass


class AlreadyRunning(SupervisorError):
    pass


@dataclass
class Status:
    state: str
    helper_pid: int | None
    last_event: dict | None
    last_error: str | None
    last_heartbeat: float | None
    config_revision: int | None
    attached: bool
    detail: dict = field(default_factory=dict)

    def health(self) -> str:
        # Keeping the fold here means the page and the export cannot disagree about
        # whether a running helper with a fresh error is healthy.
        #
        # A running engine with no trigger is NOT healthy. It was reporting green while
        # listening for nothing, which is how "I pressed Start and nothing happens" became
        # a green app with a silent engine: the engine itself knew and said
        # "NOT READY: no trigger is configured", and nobody above it listened.
        if self.state in DEAD_STATES:
            return "red"
        if self.state == "running" and self.last_error is not None:
            return "red"
        # Only when we actually know: an absent key means "not reported", which is not the
        # same as "no trigger configured".
        detail = self.detail or {}
        if self.state == "running" and "trigger" in detail and not detail["trigger"]:
            return "red"
        if self.state == "running" and not self.attached:
            return "green"
        return "amber"

    def needs_trigger(self) -> bool:
        """Running, but unable to act: the page says so instead of showing a live dot."""
        return self.state == "running" and not (self.detail or {}).get("trigger")

    def to_dict(self) -> dict:
        return {
            "state": self.state,
            "health": self.health(),
            "helper_pid": self.helper_pid,
            "last_event": self.last_event,
            "last_error": self.last_error,
            "last_heartbeat": self.last_heartbeat,
            "config_revision": self.config_revision,
            "attached": self.attached,
            # The page needs this to tell "running" from "running but deaf to the pad".
            "detail": self.detail or {},
        }


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (ValueError, OSError):
        return False


def _looks_like_helper(pid: int, script: Path | None = None) -> bool:
    try:
        cmdline = Path(f"/proc/{int(pid)}/cmdline").read_bytes().replace(b"\0", b" ")
    except OSError:
        return True
    text = cmdline.decode("utf-8", "replace").lower()
    # The script name the supervisor was given is checked separately below; these are
    # the names a stray process may carry in its argv after a rename, which is what a
    # leftover from an older install looks like.
    if "gamepadspeak_engine" in text or "gamepadspeak_helper" in text or "worker_stub" in text:
        return True
    return bool(script and script.name.lower() in text)


class Supervisor:
    def __init__(self, config: dict, *, python: str | Path | None = None,
                 script: str | Path | None = None, argv: Sequence[str] | None = None,
                 heartbeat_timeout: float = 3.0, max_misses: int = 2,
                 backoff=(0.5, 1.0, 2.0, 4.0, 8.0),
                 env: Mapping[str, str] | None = None,
                 on_event: Callable[[dict], None] | None = None):
        self.config = config
        self.python = Path(python) if python is not None else paths.helper_python()
        self.script = Path(script) if script is not None else paths.helper_script()
        self.argv = list(argv or [])
        self.heartbeat_timeout = float(heartbeat_timeout)
        self.max_misses = int(max_misses)
        self.backoff = tuple(float(value) for value in backoff)
        self.env = dict(env) if env is not None else dict(os.environ)
        self.on_event = on_event

        self._proc: subprocess.Popen | None = None
        self._lock_fd: int | None = None
        self._lock_owned = False
        self._attached_pid: int | None = None
        self._phase = "stopped"
        self._stopping = False
        self._fatal = False
        self._last_error: str | None = None
        self._last_event: dict | None = None
        self._last_heartbeat: float | None = None
        self._spawned_at: float | None = None
        self._config_revision: int | None = None
        self._events: list[dict] = []
        self._invalid: set[int] = set()
        self._in_flight: set[int] = set()
        self._reader: threading.Thread | None = None
        self._monitor: threading.Thread | None = None
        self._restart_attempts = 0
        self._gave_up = False
        self._lock_guard = threading.Lock()

    # -- lock -------------------------------------------------------------
    def _lock_pid(self) -> int | None:
        try:
            text = paths.lock_path().read_text(encoding="utf-8").strip()
            return int(text.split()[0])
        except (OSError, ValueError, IndexError):
            return None

    def _acquire_lock(self) -> bool:
        path = paths.lock_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        for _attempt in range(2):
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pid = self._lock_pid()
                if pid is not None and _pid_alive(pid):
                    if _looks_like_helper(pid, self.script):
                        self._attached_pid = pid
                        self._phase = "running"
                        return False
                    raise AlreadyRunning(
                        f"another GamepadSpeak process is already running (pid {pid})")
                try:
                    path.unlink()
                except OSError:
                    raise AlreadyRunning("the helper lock exists and cannot be cleared")
                continue
            os.write(fd, str(os.getpid()).encode("ascii"))
            os.fsync(fd)
            self._lock_fd = fd
            self._lock_owned = True
            return True
        raise AlreadyRunning("could not acquire the helper lock")

    def _write_lock_pid(self, pid: int) -> None:
        if not self._lock_owned or self._lock_fd is None:
            return
        try:
            os.lseek(self._lock_fd, 0, os.SEEK_SET)
            os.ftruncate(self._lock_fd, 0)
            os.write(self._lock_fd, str(pid).encode("ascii"))
        except OSError:
            pass

    def _release_lock(self) -> None:
        with self._lock_guard:
            if self._lock_owned:
                try:
                    paths.lock_path().unlink()
                except OSError:
                    pass
                self._lock_owned = False
            if self._lock_fd is not None:
                try:
                    os.close(self._lock_fd)
                except OSError:
                    pass
                self._lock_fd = None

    # -- spawning and reading --------------------------------------------
    @staticmethod
    def _reachable_paths() -> list[str]:
        """Directories this process imports from that a child would not otherwise see.

        The AppImage launcher runs the app under ``-I`` and inserts the bundled
        ``site-packages`` and ``lib`` directories in code, because ``-I`` ignores
        PYTHONPATH. A child started plainly inherits the interpreter but none of those
        inserts, so the engine could not import numpy inside the shipped image even though
        the app itself could: pressing Start produced
        "The engine cannot start: No module named 'numpy'".

        Rebuilding PYTHONPATH from this process's own sys.path - rather than from the
        environment - keeps the old protection against a leaked PYTHONPATH while making the
        child see exactly what the parent sees.
        """
        wanted = []
        for entry in sys.path:
            if not entry or entry in (".", "..") or entry in wanted:
                continue
            if entry.endswith("site-packages") or os.path.isdir(os.path.join(entry,
                                                                             "gamepadspeak")):
                wanted.append(entry)
        return wanted

    def _spawn(self) -> None:
        command = [str(self.python), str(self.script), *self.argv]
        environment = dict(self.env)
        environment.setdefault("PYTHONUNBUFFERED", "1")
        reachable = self._reachable_paths()
        if reachable:
            existing = environment.get("PYTHONPATH")
            environment["PYTHONPATH"] = os.pathsep.join(
                reachable + ([existing] if existing else []))
        self._proc = subprocess.Popen(
            command,
            cwd=str(paths.repo_root()),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            start_new_session=True,
            env=environment,
        )
        self._spawned_at = time.monotonic()
        self._last_heartbeat = None
        self._phase = "starting"
        self._write_lock_pid(self._proc.pid)
        self._reader = threading.Thread(target=self._read_loop, args=(self._proc,),
                                        daemon=True)
        self._reader.start()
        self._monitor = threading.Thread(target=self._monitor_exit, args=(self._proc,),
                                         daemon=True)
        self._monitor.start()
        self._wait_ready()

    def _wait_ready(self, limit: float = 1.0) -> None:
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            if self._phase in ("running", "failed"):
                return
            if self._proc is None or self._proc.poll() is not None:
                return
            time.sleep(0.01)

    def _record(self, event: dict) -> None:
        try:
            rid = int(event.get("request_id"))
        except (TypeError, ValueError):
            rid = None
        if rid is not None and rid in self._invalid:
            return
        known = event.get("event")
        self._last_event = event
        try:
            revision = int(event.get("config_revision"))
        except (TypeError, ValueError):
            revision = None
        if revision is not None:
            self._config_revision = revision
        if known == "heartbeat":
            self._last_heartbeat = time.monotonic()
        elif known == "ready":
            self._phase = "running"
            self._last_error = None
            self._last_heartbeat = self._last_heartbeat or time.monotonic()
        elif known == "error":
            message = str(event.get("message") or "The helper reported an error.")
            detail = event.get("detail") if isinstance(event.get("detail"), dict) else {}
            if detail.get("fatal"):
                self._fatal = True
                self._phase = "failed"
                self._last_error = message
            else:
                self._last_error = message
            if rid is not None:
                self._in_flight.discard(rid)
        if known in _ACTIVE_EVENTS and rid is not None:
            self._in_flight.add(rid)
        elif known == "sent" and rid is not None:
            self._in_flight.discard(rid)
        self._events.append(event)
        callback = self.on_event
        if callback is not None:
            try:
                callback(event)
            except Exception:
                pass

    def _read_loop(self, proc: subprocess.Popen) -> None:
        stream = proc.stdout
        if stream is None:
            return
        try:
            for line in stream:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    event = json.loads(stripped)
                except ValueError:
                    # The engine writes JSON lines for the protocol and plain sentences for a
                    # human. Dropping the sentences is how a "no beep" report became
                    # undiagnosable: the line saying why was thrown away here.
                    applog.append("engine.log", stripped)
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("v") != V or event.get("event") not in KNOWN_EVENTS:
                    continue
                self._record(event)
        except (OSError, ValueError):
            pass

    def _monitor_exit(self, proc: subprocess.Popen) -> None:
        code = proc.wait()
        if self._stopping or self._attached_pid is not None:
            return
        if self._fatal:
            self._release_lock()
            return
        if not self._lock_owned:
            return
        if self._restart_attempts >= len(self.backoff):
            self._phase = "failed"
            self._gave_up = True
            self._last_error = (
                self._last_error or
                f"The helper exited with code {code} and the restart budget is exhausted.")
            self._release_lock()
            return
        delay = self.backoff[self._restart_attempts]
        self._restart_attempts += 1
        self._last_error = f"The helper exited with code {code}; retrying in {delay:g}s."
        deadline = time.monotonic() + delay
        while time.monotonic() < deadline:
            if self._stopping:
                return
            time.sleep(0.05)
        if self._stopping or self._fatal:
            return
        try:
            self._spawn()
        except Exception as exc:
            self._phase = "failed"
            self._last_error = f"The helper could not be restarted: {exc}"
            self._release_lock()

    # -- public API -------------------------------------------------------
    def start(self) -> Status:
        if self._attached_pid is not None:
            raise AlreadyRunning("this supervisor is already attached to a helper")
        if self._proc is not None and self._proc.poll() is None:
            raise AlreadyRunning("this supervisor already started a helper")
        self._stopping = False
        self._fatal = False
        self._restart_attempts = 0
        self._gave_up = False
        acquired = self._acquire_lock()
        if not acquired:
            return self.status()
        try:
            self._spawn()
        except Exception as exc:
            self._phase = "failed"
            self._last_error = f"The helper could not be started: {exc}"
            self._release_lock()
            raise SupervisorError(self._last_error) from exc
        return self.status()

    def stop(self, timeout: float = 5.0) -> Status:
        self._stopping = True
        if self._attached_pid is not None:
            return self.status()
        proc = self._proc
        if proc is None:
            self._phase = "stopped"
            self._release_lock()
            return self.status()
        if proc.poll() is None:
            try:
                self._send({"v": V, "cmd": "shutdown"})
            except Exception:
                pass
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        if self._reader is not None:
            self._reader.join(timeout=1.0)
        self._proc = None
        self._phase = "stopped"
        self._release_lock()
        return self.status()

    def _send(self, message: dict) -> bool:
        proc = self._proc
        if proc is None or proc.poll() is not None or proc.stdin is None:
            return False
        try:
            proc.stdin.write(json.dumps(message, separators=(",", ":")) + "\n")
            proc.stdin.flush()
            return True
        except (OSError, ValueError):
            return False

    def cancel(self, request_id: int | None = None) -> bool:
        if request_id is None:
            targets = set(self._in_flight)
            self._invalid.update(targets)
            sent = self._send({"v": V, "cmd": "cancel", "request_id": None})
            return sent
        try:
            rid = int(request_id)
        except (TypeError, ValueError):
            return False
        self._invalid.add(rid)
        return self._send({"v": V, "cmd": "cancel", "request_id": rid})

    def status(self) -> Status:
        if self._attached_pid is not None:
            alive = _pid_alive(self._attached_pid)
            return Status(
                state="running" if alive else "stopped",
                helper_pid=self._attached_pid,
                last_event=None,
                last_error=None if alive else "The attached helper is no longer running.",
                last_heartbeat=None,
                config_revision=None,
                attached=True,
            )
        proc = self._proc
        pid = proc.pid if proc is not None else None
        alive = proc is not None and proc.poll() is None
        stale = False
        last_error = self._last_error
        if self._phase == "failed":
            state = "failed"
        elif not alive:
            state = "stopped" if self._phase == "stopped" else (
                "failed" if self._gave_up else "starting")
        else:
            latest = self._last_heartbeat if self._last_heartbeat is not None else self._spawned_at
            if latest is not None and \
                    time.monotonic() - latest > self.heartbeat_timeout * self.max_misses:
                stale = True
                state = "stalled"
                # A red pill with no sentence tells the user nothing, and this is the
                # one red state the supervisor reaches on its own. Say which of the two
                # causes it is, because they have different fixes.
                if last_error is None:
                    missed = time.monotonic() - latest
                    if self._last_heartbeat is None:
                        last_error = (
                            f"The helper has been running for {missed:.0f} s and has never "
                            "sent a heartbeat, so it is treated as dead. A helper build that "
                            "does not report events lands here; otherwise check its log.")
                    else:
                        last_error = (
                            f"The helper is still running but has sent no heartbeat for "
                            f"{missed:.0f} s, so it is treated as hung.")
            elif self._phase == "running":
                state = "running"
            else:
                state = "starting"
        return Status(
            state=state,
            helper_pid=pid,
            last_event=self._last_event,
            last_error=last_error,
            last_heartbeat=self._last_heartbeat,
            config_revision=self._config_revision,
            attached=False,
            detail={"stale": stale, "alive": alive},
        )

    def events(self, since: int = 0) -> list[dict]:
        try:
            start = max(0, int(since))
        except (TypeError, ValueError):
            start = 0
        return [dict(event) for event in self._events[start:]]

    def is_alive(self) -> bool:
        status = self.status()
        if status.attached:
            return status.state == "running"
        proc = self._proc
        return (proc is not None and proc.poll() is None
                and status.state in ("running", "starting"))
