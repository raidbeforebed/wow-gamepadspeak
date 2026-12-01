"""The token-gated HTTP server that serves the one local UI page."""

from __future__ import annotations

import hmac
import json
import sys
import threading
from dataclasses import asdict
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from gamepadspeak import __version__
from gamepadspeak.core import applog, audio, controller, paths, speech
from gamepadspeak.core.config import ConfigError
from gamepadspeak.core.supervisor import AlreadyRunning, SupervisorError, V

from .state import EVENT_CAP, Session

API_SCHEMA = 1
TOKEN_PARAM = "t"
CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "connect-src 'self'; img-src data:;"
)
PAGE = Path(__file__).with_name("page.html")
UNAUTHORIZED_PAGE = (
    b"<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
    b"<title>GamepadSpeak</title></head><body><main>"
    b"<h1>This page is served to one session only</h1>"
    b"<p>Open the URL that python3 -m webui printed, including its token.</p>"
    b"</main></body></html>"
)


class BadRequest(Exception):
    pass


class WebUIServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, *, session, page):
        self.session = session
        self.token = session.token
        self.page = page
        super().__init__(address, handler)

    def server_close(self):
        try:
            self.session.shutdown()
        finally:
            super().server_close()


def create_server(session: Session, host="127.0.0.1", port=0):
    if host != "127.0.0.1":
        raise ValueError("the UI only binds 127.0.0.1; use an SSH tunnel for remote access")
    page = PAGE.read_bytes()
    return WebUIServer((host, int(port)), Handler, session=session, page=page)


def _log_failing_legs(report) -> None:
    """Write the failing legs to app.log.

    A readiness score of "4/8" is useless in a bug report: which four matters, and so does
    the sentence. Logging them here puts the answer in the file instead of in a screenshot.
    """
    legs = (report or {}).get("legs") or []
    failing = [leg for leg in legs if leg.get("status") != "pass"]
    passed = len(legs) - len(failing)
    applog.append("app.log", f"checks: {passed}/{len(legs)} passing")
    for leg in failing:
        fix = f"  | fix: {leg['fix']}" if leg.get("fix") else ""
        applog.append("app.log",
                      f"  {leg.get('status', 'unknown'):>7}  {leg.get('id')}: "
                      f"{leg.get('message')}{fix}")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "GamepadSpeakUI/1"

    def log_message(self, fmt, *args):
        pass

    @property
    def session(self):
        return self.server.session

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def _dispatch(self, method):
        parsed = urlsplit(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        if path.startswith("/api/"):
            if not self._authorized(query):
                self._json(401, {"error": "unauthorized"})
                return
            try:
                self._api(path, query, method, self._body_bytes())
            except BadRequest as exc:
                self._json(400, {"error": str(exc)})
            except ConfigError as exc:
                self._json(400, {"error": str(exc)})
            except Exception as exc:
                if getattr(self, "_responded", False):
                    # The client already has its answer, so a second status line would be a
                    # protocol error, and silence would hide the fault completely. Say it
                    # where a person can still see it.
                    print(f"webui: {path} failed after responding: "
                          f"{type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
                    return
                self._json(500, {"error": f"{type(exc).__name__}: {exc}"})
            return
        if method == "GET" and path == "/":
            if not self._authorized(query):
                self._html(401, UNAUTHORIZED_PAGE)
                return
            self._html(200, self.server.page)
            return
        self._json(404, {"error": "not found"})

    def _authorized(self, query):
        supplied = (query.get(TOKEN_PARAM) or [""])[0]
        if not supplied:
            supplied = self.headers.get("X-GPS-Token") or ""
        if not supplied:
            return False
        try:
            return hmac.compare_digest(
                supplied.encode("utf-8"), self.server.token.encode("ascii")
            )
        except (UnicodeEncodeError, TypeError):
            return False

    def _body_bytes(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise BadRequest("the Content-Length header is not a number")
        if length <= 0:
            return b""
        return self.rfile.read(length)

    def _body(self, raw):
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise BadRequest("the request body is not valid JSON") from exc
        if not isinstance(data, dict):
            raise BadRequest("the request body must be a JSON object")
        return data

    def _api(self, path, query, method, raw):
        if method == "GET":
            return self._get(path, query)
        if method == "POST":
            return self._post(path, raw)
        return self._json(405, {"error": "method not allowed"})

    def _get(self, path, query):
        if path == "/api/healthz":
            return self._json(200, {"schema": API_SCHEMA, "ok": True})
        if path == "/api/checks":
            report = self.session.checks()
            # The page asks for this the moment it loads, so the first run of the day is
            # recorded without anyone pressing anything.
            if getattr(self.session, "last_report_logged", None) != report.get("checked_at"):
                _log_failing_legs(report)
                self.session.last_report_logged = report.get("checked_at")
            return self._json(200, report)
        if path == "/api/status":
            return self._json(200, self._status())
        if path == "/api/events":
            return self._json(200, self._events(query))
        if path == "/api/pad":
            return self._json(200, self._pad())
        if path == "/api/audio":
            return self._json(200, self._audio())
        if path == "/api/speech":
            return self._json(200, self._speech())
        if path == "/api/logs":
            return self._logs(query)
        if path == "/api/config":
            return self._json(200, self._config())
        if path == "/api/export":
            return self._export()
        return self._json(404, {"error": "not found"})

    def _post(self, path, raw):
        if path == "/api/checks/refresh":
            report = self.session.checks(refresh=True)
            _log_failing_legs(report)
            return self._json(200, report)
        if path == "/api/config":
            return self._save_config(self._body(raw))
        if path == "/api/helper/start":
            return self._helper_start()
        if path == "/api/helper/stop":
            return self._helper_stop()
        if path == "/api/helper/capture":
            return self._helper_capture(self._body(raw))
        if path == "/api/audio/test":
            return self._audio_test(self._body(raw))
        if path == "/api/speech/test":
            return self._speech_test()
        if path == "/api/quit":
            return self._quit()
        return self._json(404, {"error": "not found"})

    def _quit(self):
        """Stop the whole app from the page.

        This exists because the tray carries no menu: its icon opens the UI, so the UI has
        to be able to close the app, or the only way out would be a terminal.

        The reply is written before the shutdown starts. Doing it the other way round kills
        the socket mid-response, the page shows a network error, and the person presses the
        button again on a server that is already gone.
        """
        self._json(202, {"ok": True, "stopping": True})

        hook = getattr(self.session, "quit_hook", None)
        if callable(hook):
            # The tray owns the process lifetime when it is running, so it gets to decide
            # how everything stops.
            threading.Thread(target=hook, name="gamepadspeak-quit", daemon=True).start()
            return

        def stop():
            # Both: shutdown() ends the engine and releases any wait on the session's quit
            # event, server.shutdown() ends the serving loop.
            self.session.shutdown()
            self.server.shutdown()

        threading.Thread(target=stop, name="gamepadspeak-quit", daemon=True).start()

    def _status(self):
        return {
            "schema": API_SCHEMA,
            "version": __version__,
            "config_revision": self.session.revision,
            "supervisor": self.session.status(),
        }

    def _events(self, query):
        try:
            since = int((query.get("since") or ["0"])[0])
        except ValueError:
            raise BadRequest("since must be an integer")
        since = max(0, since)
        batch = self.session.events(since)[:EVENT_CAP]
        status = self.session.status()
        return {
            "schema": API_SCHEMA,
            "events": batch,
            "next": since + len(batch),
            "health": status.get("health"),
            "last_error": status.get("last_error"),
        }

    def _pad(self):
        cfg = self.session.cfg
        pads = []
        error = None
        try:
            pads = [asdict(pad) for pad in controller.list_pads()]
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        capture = None
        for event in reversed(self.session.events()):
            if event.get("event") == "pad_captured":
                capture = event
                break
        if capture is not None:
            # Applying it here is what makes a capture stick. The page polls this endpoint
            # while it waits, so the write happens once, guarded by captured_at, and the next
            # engine start is configured from a file that knows about the gesture.
            body = capture.get("capture") or {}
            stamp = body.get("captured_at")
            if body.get("ok") and stamp and stamp != self.session.last_applied_capture:
                self.session.last_applied_capture = stamp
                self.session.apply_capture(body)
                cfg = self.session.cfg
        payload = {
            "schema": API_SCHEMA,
            "configured": {
                "trigger": cfg.get("trigger") or {},
                "modifier": cfg.get("modifier") or {},
            },
            "pads": pads,
            "capture": capture,
        }
        if error is not None:
            payload["error"] = error
        return payload

    def _audio(self):
        cfg = self.session.cfg
        section = cfg.get("audio") or {}
        configured = section.get("device")
        # No audio._load_portaudio() pre-flight: every PortAudio call in this process is one
        # more chance for a C library to take the app down. The child reports its own error.
        try:
            # Not audio.enumerate_inputs(): this runs in the UI process, and PortAudio
            # has segfaulted there. A crash must cost a 500, not the session.
            report = audio.probe_microphone({})
        except Exception as exc:
            return {
                "schema": API_SCHEMA,
                "devices": [],
                "configured": configured,
                "error": f"{type(exc).__name__}: {exc}",
            }
        devices = [audio.Device(**entry) for entry in report.get("devices", [])]
        chosen = None
        for device in devices:
            if configured is not None and device.name == configured:
                chosen = device
                break
        if chosen is None:
            for device in devices:
                if device.is_default:
                    chosen = device
                    break
        if chosen is None and devices:
            chosen = devices[0]
        return {
            "schema": API_SCHEMA,
            "devices": [device.to_dict() for device in devices],
            "configured": configured,
            "min_rms": section.get("min_rms"),
            "looks_like_monitor": bool(chosen.looks_like_monitor) if chosen else False,
        }

    def _speech(self):
        cfg = self.session.cfg
        section = cfg.get("speech") or {}
        _value, present = speech._token(cfg)
        return {
            "schema": API_SCHEMA,
            "endpoint": speech.endpoint(cfg),
            "token_present": present,
            "language": section.get("language"),
        }

    def _logs(self, query):
        directory = paths.log_dir()
        files = []
        try:
            candidates = sorted(
                (path for path in directory.glob("*.log")
                 if not path.is_symlink() and path.is_file()),
                key=lambda path: path.name,
            )
        except OSError:
            candidates = []
        for path in candidates:
            try:
                stat = path.stat()
            except OSError:
                continue
            files.append({
                "name": path.name,
                "size": stat.st_size,
                "mtime": datetime.fromtimestamp(stat.st_mtime, timezone.utc)
                .isoformat(timespec="seconds")
                .replace("+00:00", "Z"),
            })
        available = {item["name"] for item in files}
        name = (query.get("name") or [None])[0]
        if name is None:
            name = files[0]["name"] if files else None
        if name is not None and name not in available:
            return self._json(400, {"error": "unknown log file"})
        try:
            count = int((query.get("lines") or ["200"])[0])
        except ValueError:
            raise BadRequest("lines must be an integer")
        count = max(0, min(count, 2000))
        lines = []
        truncated = False
        if name is not None:
            try:
                text = (directory / name).read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                return self._json(400, {"error": f"could not read that log: {exc}"})
            all_lines = text.splitlines()
            if count == 0:
                truncated = bool(all_lines)
            else:
                lines = all_lines[-count:]
                truncated = len(all_lines) > len(lines)
        return self._json(200, {
            "schema": API_SCHEMA,
            "files": files,
            "name": name,
            "lines": lines,
            "truncated": truncated,
        })

    def _config(self):
        return {
            "schema": API_SCHEMA,
            "config": self.session.redacted_config(),
            "path": str(self.session.config_path),
        }

    def _save_config(self, body):
        raw = body.get("config")
        if not isinstance(raw, dict):
            raise BadRequest("config must be a JSON object")
        revision = self.session.update_config(raw)
        return self._json(200, {"schema": API_SCHEMA, "revision": revision})

    def _helper_start(self):
        if self.session.supervisor is None:
            return self._json(400, {"schema": API_SCHEMA,
                                    "error": "the helper is disabled"})
        try:
            status = self.session.supervisor.start()
        except AlreadyRunning as exc:
            applog.append("app.log", "engine start refused: already running")
            return self._json(409, {"schema": API_SCHEMA, "error": str(exc)})
        except SupervisorError as exc:
            # The one line that answers "I pressed Start and nothing happened".
            applog.append("app.log", f"engine start failed: {exc}")
            return self._json(500, {"schema": API_SCHEMA, "error": str(exc)})
        # The fields on Status are helper_pid and detail; asking for a .pid invented an
        # AttributeError that the request turned into a 500, which is why this line names
        # what actually exists rather than what would have been convenient.
        detail = status.detail or {}
        applog.append("app.log",
                      f"engine start requested: pid={status.helper_pid} "
                      f"trigger={detail.get('trigger') or 'none'} "
                      f"modifier={detail.get('modifier') or 'none'}")
        return self._json(200, {"schema": API_SCHEMA, **status.to_dict()})

    def _helper_stop(self):
        if self.session.supervisor is None:
            return self._json(400, {"schema": API_SCHEMA,
                                    "error": "the helper is disabled"})
        applog.append("app.log", "engine stop requested")
        try:
            status = self.session.supervisor.stop()
        except SupervisorError as exc:
            return self._json(500, {"schema": API_SCHEMA, "error": str(exc)})
        return self._json(200, {"schema": API_SCHEMA, **status.to_dict()})

    def _helper_capture(self, body):
        if self.session.supervisor is None:
            return self._json(200, {"schema": API_SCHEMA, "sent": False})
        try:
            window = int(body.get("window_ms", 5000))
        except (TypeError, ValueError):
            raise BadRequest("window_ms must be an integer")
        window = max(50, min(window, 10000))
        sent = self.session.supervisor._send(
            {"v": V, "cmd": "capture_start", "window_ms": window}
        )
        return self._json(200, {"schema": API_SCHEMA, "sent": bool(sent)})

    def _audio_test(self, body):
        section = self.session.cfg.get("audio") or {}
        device = body.get("device", section.get("device"))
        duration = 2.0
        try:
            reading = audio.level(duration, device)
        except Exception as exc:
            reading = {"rms": 0.0, "peak": 0.0, "seconds": 0.0,
                       "error": f"{type(exc).__name__}: {exc}"}
        try:
            floor = float(section.get("min_rms", 0.008))
        except (TypeError, ValueError):
            floor = 0.008
        verdict = audio.silence_verdict(
            float(reading.get("rms") or 0.0),
            float(reading.get("seconds") or 0.0),
            floor,
        )
        return self._json(200, {
            "schema": API_SCHEMA,
            "reading": reading,
            "min_rms": floor,
            "verdict": {
                "silent": verdict.silent,
                "reason": verdict.reason,
                "message": verdict.message,
            },
        })

    def _speech_test(self):
        cfg = self.session.cfg
        if self.session.use_helper:
            result = speech.verify(cfg)
        else:
            result = speech.health(cfg)
        return self._json(200, {"schema": API_SCHEMA, **asdict(result)})

    def _export(self):
        document = self.session.export()
        body = json.dumps(document, indent=2, ensure_ascii=False).encode("utf-8")
        filename = self.session.export_filename()
        self._send(
            200,
            body,
            "application/json",
            {"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    def _json(self, code, data, extra_headers=None):
        body = json.dumps(
            data, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        self._send(code, body, "application/json; charset=utf-8", extra_headers)

    def _html(self, code, body):
        if not isinstance(body, bytes):
            body = body.encode("utf-8")
        self._send(code, body, "text/html; charset=utf-8")

    def _send(self, code, body, content_type, extra_headers=None):
        self._responded = True
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass
