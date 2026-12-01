"""The live state one served UI session reads and writes."""

from __future__ import annotations

import copy
import os
import secrets
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from gamepadspeak import __version__, check as check_module
from gamepadspeak.core import applog, config, launch, paths
from gamepadspeak.core.supervisor import Status, Supervisor

CHECK_CACHE_SECONDS = 2.0
EVENT_CAP = 200
EXPORT_EVENTS = 100


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def migrate_legacy(config_path=None, legacy=None):
    """Import the pre-UI settings once, on the first run.

    `core.config.migrate` knows how to read `local/trigger.json` and `local/wow-dir.txt`
    and refuses to overwrite an existing `config.json`. Nothing called it until this
    function existed, so an install that predates the config move opened the new UI
    unconfigured even though its settings were sitting in the checkout. The UI is the
    writer of `config.json` (docs/ui-spec.md, "Configuration"), so the one-shot import
    belongs here and not in `gamepadspeak check`, which stays read-only.
    """
    target = Path(config_path) if config_path is not None else paths.config_path()
    return config.migrate(list(legacy) if legacy is not None else None, path=target)


def migration_document(result) -> dict | None:
    """The JSON-safe record of a migration attempt, for the diagnostics export."""
    if result is None:
        return None
    return {
        "migrated": bool(result.migrated),
        "source": result.source,
        "wrote": result.wrote,
        "dropped": list(result.dropped),
    }


class Session:
    """Everything a request needs: the token, config, supervisor, and caches."""

    #: What to call when the page asks the app to quit. `ui --tray` sets this to the tray's
    #: own quit path, because there the process ends when the *tray* ends, not when the HTTP
    #: server does: serve_forever runs on a daemon thread, so stopping it alone leaves the
    #: process alive with no window and no icon. Left as None, the server falls back to
    #: shutting itself down, which is correct for `--no-tray`.
    quit_hook = None

    #: The checked_at of the last report written to the log, so polling the page does not
    #: append the same eight lines every second.
    last_report_logged = None

    #: captured_at of the last gesture written to the config, so a polled endpoint applies it
    #: once rather than on every refresh.
    last_applied_capture = None

    def __init__(
        self,
        config_path=None,
        use_helper=True,
        helper_script=None,
        helper_argv=None,
        heartbeat_timeout=3.0,
        check_interval=CHECK_CACHE_SECONDS,
        migration=None,
    ):
        self.config_path = Path(config_path) if config_path is not None else paths.config_path()
        self.cfg = config.load(self.config_path)
        self.migration = migration_document(migration)
        self.use_helper = bool(use_helper)
        self.token = secrets.token_urlsafe(32)
        #: Set when anything asks the app to stop: the page's Quit button, the tray, or a
        #: signal. Without it, `--no-tray` blocks on a private event that no request can
        #: reach, and the Quit button answers 202 and does nothing.
        self.quit_event = threading.Event()
        self.revision = 0
        self.check_interval = float(check_interval)
        self._check_lock = threading.Lock()
        self._check_report = None
        self._check_at = 0.0
        self.supervisor = None
        if self.use_helper:
            kwargs = {"heartbeat_timeout": float(heartbeat_timeout)}
            if helper_argv is not None:
                kwargs["argv"] = list(helper_argv)
            elif helper_script is None:
                # The installed helper, started the way the UI means it: speaking the
                # protocol, from the configuration file this page writes.  Without this
                # the helper started from defaults and never said a word, which is why
                # the Start button turned the page red on a real install.
                kwargs["argv"] = self.helper_argv()
            if helper_script is not None:
                # A test helper is disposable: do not let the supervisor
                # restart it behind the UI's back after a kill.
                kwargs["script"] = Path(helper_script)
                kwargs["python"] = sys.executable
                kwargs["backoff"] = ()
            self.supervisor = Supervisor(self.cfg, **kwargs)

    def helper_argv(self):
        """The command line the installed helper is started with, from this config."""
        return ["--events", *launch.helper_argv(self.cfg, config_path=str(self.config_path))]

    def checks(self, refresh=False):
        with self._check_lock:
            now = time.monotonic()
            cached = (
                self._check_report is not None
                and now - self._check_at < self.check_interval
            )
            if cached and not refresh:
                return copy.deepcopy(self._check_report)
            report = check_module.run_check(self.cfg)
            self._check_report = report
            self._check_at = time.monotonic()
            return copy.deepcopy(report)

    def status(self):
        if self.supervisor is None:
            return Status("stopped", None, None, None, None, self.revision, False).to_dict()
        return self.supervisor.status().to_dict()

    def events(self, since=0):
        if self.supervisor is None:
            return []
        return self.supervisor.events(since)

    def redacted_config(self):
        data = copy.deepcopy(self.cfg)
        speech = data.get("speech")
        if not isinstance(speech, dict):
            speech = {}
        token_file = speech.get("token_file")
        speech["token_file"] = None
        speech["token_file_set"] = bool(token_file)
        data["speech"] = speech
        return data

    def apply_capture(self, capture):
        """Persist a captured gesture as the trigger and modifier.

        The engine captured "BACK with TRIGGERRIGHT" three times while the page still showed
        no trigger, because a pad_captured event was only ever read back for display. Nothing
        wrote it to the config, so the next engine start was configured from a file that had
        never heard of the gesture.
        """
        if not isinstance(capture, dict) or not capture.get("ok"):
            return None
        trigger = {}
        if capture.get("sdl_button"):
            trigger["sdl_button"] = capture["sdl_button"]
        elif capture.get("sdl_axis"):
            trigger["sdl_axis"] = capture["sdl_axis"]
        if not trigger:
            return None
        if capture.get("pad_guid"):
            trigger["pad_guid"] = capture["pad_guid"]
        trigger["captured_at"] = capture.get("captured_at")

        modifier = {}
        # Whichever half was not the trigger is the thing to hold.
        if capture.get("sdl_axis") and capture.get("sdl_button"):
            modifier["sdl_axis"] = capture["sdl_axis"]
        elif capture.get("sdl_axis") and not capture.get("sdl_button"):
            modifier["sdl_button"] = capture["sdl_axis"]

        updated = copy.deepcopy(self.cfg)
        updated["trigger"] = trigger
        if modifier:
            updated["modifier"] = modifier
        self.update_config(updated)
        applog.append("app.log",
                      f"pad captured: trigger={trigger.get('sdl_button') or trigger.get('sdl_axis')}"
                      f" modifier={modifier.get('sdl_axis') or modifier.get('sdl_button') or 'none'}")
        return trigger

    def update_config(self, raw):
        validated = config.validate(raw)
        config.save(validated, self.config_path)
        self.cfg = validated
        with self._check_lock:
            self._check_report = None
            self._check_at = 0.0
        self.revision += 1
        return self.revision

    def _secrets(self):
        secrets = set()
        speech = self.cfg.get("speech")
        if isinstance(speech, dict):
            token_file = speech.get("token_file")
            if token_file:
                secrets.add(str(token_file))
                try:
                    value = Path(token_file).read_text(encoding="utf-8").strip()
                except (OSError, UnicodeDecodeError):
                    value = ""
                if value:
                    secrets.add(value)
        for event in self.events():
            text = event.get("text")
            if isinstance(text, str) and text:
                secrets.add(text)
            detail = event.get("detail")
            if isinstance(detail, dict):
                transcript = detail.get("transcript")
                if isinstance(transcript, str) and transcript:
                    secrets.add(transcript)
        return secrets

    @staticmethod
    def _scrub(value, secrets):
        if isinstance(value, str):
            for secret in secrets:
                if secret in value:
                    value = value.replace(secret, "[redacted]")
            return value
        if isinstance(value, list):
            return [Session._scrub(item, secrets) for item in value]
        if isinstance(value, dict):
            return {key: Session._scrub(item, secrets) for key, item in value.items()}
        return value

    def export(self):
        report = self.checks()
        for leg in report.get("legs", []):
            detail = leg.get("detail")
            if isinstance(detail, dict):
                detail.pop("transcript", None)
        status = self.status()
        secrets = self._secrets()
        events = []
        for event in self.events()[-EXPORT_EVENTS:]:
            item = {
                "event": event.get("event"),
                "request_id": event.get("request_id"),
                "ts": event.get("ts"),
            }
            if "message" in event:
                item["message"] = event.get("message")
            events.append(item)
        document = {
            "schema": 1,
            "generated_at": _now(),
            "app": {
                "version": __version__,
                "python": sys.version.split()[0],
                "platform": sys.platform,
            },
            "checks": report,
            "supervisor": status,
            "events": events,
            "config": self.redacted_config(),
            "migration": self.migration,
            "environment": {
                key: os.environ.get(key)
                for key in ("XDG_SESSION_TYPE", "DISPLAY", "WAYLAND_DISPLAY")
            },
            "redactions": [
                "speech token file path",
                "speech token value",
                "transcripts",
            ],
        }
        return self._scrub(document, secrets)

    def export_filename(self):
        return "gamepadspeak-diagnostics-" + _stamp() + ".json"

    def shutdown(self):
        self.quit_event.set()
        if self.supervisor is not None:
            try:
                self.supervisor.stop()
            except Exception:
                pass
