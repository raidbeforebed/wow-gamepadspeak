#!/usr/bin/env python3
"""The served UI: token gate, route shapes, export redaction and the kill scenario."""
import copy
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from gamepadspeak import __version__  # noqa: E402
from gamepadspeak.core import config, paths, readiness  # noqa: E402
from webui import TOKEN_PARAM, Session, create_server  # noqa: E402
from webui.state import migrate_legacy  # noqa: E402

failures = []
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
       "connect-src 'self'; img-src data:;")
STUB = ROOT / "local" / "tests" / "fixtures" / "worker_stub.py"


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}{(': ' + detail) if detail else ''}")
    if not ok:
        failures.append(name)


def header(headers, name):
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return ""


def call(base, path, token=None, method="GET", body=None, headers=None):
    url = f"http://{base}{path}"
    headers = dict(headers or {})
    if token is not None:
        if method == "GET":
            separator = "&" if "?" in url else "?"
            url += f"{separator}{TOKEN_PARAM}={urllib.parse.quote(token)}"
        else:
            headers["X-GPS-Token"] = token
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers.setdefault("Content-Type", "application/json")
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with OPENER.open(request, timeout=30) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def decode(raw):
    try:
        return json.loads(raw)
    except ValueError:
        return None


def start_server(session):
    server = create_server(session, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"127.0.0.1:{server.server_address[1]}"


def stop_server(server, thread):
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def wait_json(base, token, path, predicate, timeout):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        code, _headers, raw = call(base, path, token=token)
        if code == 200:
            last = decode(raw)
            if isinstance(last, dict) and predicate(last):
                return last
        time.sleep(0.05)
    return last


def supervisor(data):
    return (data or {}).get("supervisor") or {}


def lan_address():
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("192.0.2.1", 9))
            address = probe.getsockname()[0]
        finally:
            probe.close()
    except OSError:
        return None
    if address.startswith("127.") or address == "0.0.0.0":
        return None
    return address


tmp = Path(tempfile.mkdtemp(prefix="gps-webui-"))
saved_env = {name: os.environ.get(name) for name in
             ("GAMEPADSPEAK_STATE_DIR", "GAMEPADSPEAK_CONFIG_DIR",
              "DISPLAY", "WAYLAND_DISPLAY")}
os.environ["GAMEPADSPEAK_STATE_DIR"] = str(tmp / "state")
os.environ["GAMEPADSPEAK_CONFIG_DIR"] = str(tmp / "config")
os.environ.pop("DISPLAY", None)
os.environ.pop("WAYLAND_DISPLAY", None)

token_value = "planted-speech-token-4c1f8ea2"
transcript_text = "planted transcript two mobs on the left"
token_file = tmp / "speech-token"
token_file.write_text(token_value + "\n", encoding="utf-8")

setup = copy.deepcopy(config.DEFAULT_CONFIG)
setup["speech"]["url"] = "http://127.0.0.1:1"
setup["speech"]["token_file"] = str(token_file)
setup["audio"]["device"] = "no-such-microphone"
config.save(setup)
paths.log_dir().mkdir(parents=True, exist_ok=True)
(paths.log_dir() / "helper.log").write_text("line one\nline two\n", encoding="utf-8")

main_session = None
main_server = None
main_thread = None
try:
    main_session = Session(use_helper=False)
    main_server, main_thread, base = start_server(main_session)
    token = main_session.token

    # 1. Token enforcement and unknown paths.
    code, headers, raw = call(base, "/")
    check("the page without a token is 401", code == 401, str(code))
    check("the 401 page is HTML", "text/html" in header(headers, "Content-Type"))
    check("the 401 page explains one session only",
          b"one session only" in raw.lower(), raw[:120].decode("utf-8", "replace"))
    code, _headers, _raw = call(base, "/", token="z" * len(token))
    check("a wrong token of the right length is 401", code == 401, str(code))
    other_session = Session(use_helper=False)
    other_token = other_session.token
    other_session.shutdown()
    code, _headers, _raw = call(base, "/", token=other_token)
    check("a different session token is rejected", code == 401, str(code))
    code, headers, raw = call(base, "/api/status")
    check("the API without a token is 401 JSON", code == 401, str(code))
    check("the 401 JSON body is exact",
          decode(raw) == {"error": "unauthorized"}, str(decode(raw)))
    check("the 401 API is not page HTML",
          "text/html" not in header(headers, "Content-Type"))
    code, _headers, raw = call(base, "/api/status", token=token)
    check("the API accepts the token", code == 200, str(code))
    check("no cookie is set", header(headers, "Set-Cookie") == "")
    check("the CSP header is exact", header(headers, "Content-Security-Policy") == CSP,
          header(headers, "Content-Security-Policy"))
    check("the no-store header is set",
          header(headers, "Cache-Control") == "no-store")
    check("nosniff is set",
          header(headers, "X-Content-Type-Options") == "nosniff")
    for path in ("/etc/passwd", "/../gamepadspeak"):
        code, _headers, _raw = call(base, path)
        check(f"{path} is 404", code == 404, str(code))
    code, _headers, _raw = call(base, "/api/unknown", token=token)
    check("an unknown API route is 404", code == 404, str(code))

    # 2. Loopback only.
    probe_session = Session(use_helper=False)
    try:
        raised = False
        try:
            create_server(probe_session, host="0.0.0.0", port=0)
        except ValueError:
            raised = True
        check("binding a non-loopback host is refused", raised)
    finally:
        probe_session.shutdown()
    address = lan_address()
    if address is None:
        print("[PASS] no LAN address exists to probe (skipped)")
    else:
        try:
            with socket.create_connection((address, main_server.server_address[1]),
                                          timeout=0.5):
                reachable = True
        except OSError:
            reachable = False
        check("the server is not reachable on the LAN address", not reachable, address)

    # 3. Every screen endpoint has a shaped body.
    code, _headers, raw = call(base, "/api/healthz", token=token)
    health = decode(raw) or {}
    check("healthz is schema 1 and ok", code == 200 and health ==
          {"schema": 1, "ok": True}, str(health))

    code, _headers, raw = call(base, "/api/checks", token=token)
    report = decode(raw) or {}
    check("checks is 200", code == 200, str(code))
    check("checks is the report shape", isinstance(report, dict) and
          set(report) == {"schema", "checked_at", "overall", "legs"}, str(report))
    check("checks is schema 1", report.get("schema") == 1)
    check("checks has the eight legs in order",
          [leg.get("id") for leg in report.get("legs", [])] ==
          list(readiness.LEG_IDS),
          str([leg.get("id") for leg in report.get("legs", [])]))
    check("checks overall is a known status",
          report.get("overall") in ("pass", "fail", "unknown"),
          str(report.get("overall")))

    code, _headers, raw = call(base, "/api/status", token=token)
    status = decode(raw) or {}
    check("status is schema 1", code == 200 and status.get("schema") == 1, str(code))
    check("status names the stopped helper honestly",
          supervisor(status).get("state") == "stopped",
          str(supervisor(status).get("state")))
    check("status carries health",
          supervisor(status).get("health") in ("green", "amber", "red"),
          str(supervisor(status).get("health")))
    check("status carries the version", status.get("version") == __version__,
          str(status.get("version")))
    check("status carries config_revision",
          isinstance(status.get("config_revision"), int))

    code, _headers, raw = call(base, "/api/events", token=token)
    events = decode(raw) or {}
    check("events is schema 1", code == 200 and events.get("schema") == 1, str(code))
    check("events has the documented keys",
          all(key in events for key in ("events", "next", "health", "last_error")),
          str(sorted(events)))
    check("events is empty without a helper", events.get("events") == [])

    code, _headers, raw = call(base, "/api/pad", token=token)
    pad = decode(raw) or {}
    check("pad is schema 1", code == 200 and pad.get("schema") == 1, str(code))
    check("pad has configured, pads and capture",
          all(key in pad for key in ("configured", "pads", "capture")),
          str(sorted(pad)))
    check("pad pads is a list", isinstance(pad.get("pads"), list))

    code, _headers, raw = call(base, "/api/audio", token=token)
    audio_body = decode(raw) or {}
    check("audio is schema 1", code == 200 and audio_body.get("schema") == 1, str(code))
    check("audio has a devices list",
          isinstance(audio_body.get("devices"), list))
    check("audio names the configured device",
          audio_body.get("configured") == "no-such-microphone",
          str(audio_body.get("configured")))
    if audio_body.get("error"):
        check("audio missing PortAudio says so", isinstance(audio_body["error"], str))
    else:
        check("audio has min_rms and monitor flag",
              isinstance(audio_body.get("min_rms"), (int, float)) and
              isinstance(audio_body.get("looks_like_monitor"), bool))

    code, _headers, raw = call(base, "/api/speech", token=token)
    speech = decode(raw) or {}
    check("speech is schema 1", code == 200 and speech.get("schema") == 1, str(code))
    check("speech has endpoint, token_present and language",
          speech.get("endpoint") == "http://127.0.0.1:1" and
          speech.get("token_present") is True and speech.get("language") == "en",
          str(speech))
    check("speech never returns the token",
          token_value.encode() not in raw)

    # Revision 2 deleted the addon, so its endpoints must answer 404 rather than an
    # empty success: a page that still called them would show a green box for a feature
    # that no longer exists.
    for path in ("/api/addon", "/api/addon/install"):
        code, _headers, _raw = call(base, path, token=token)
        check(f"{path} is gone", code == 404, str(code))
    code, _headers, _raw = call(base, "/api/addon/install", method="POST", body={},
                                token=token)
    check("/api/addon/install refuses even as a POST", code == 404, str(code))

    code, _headers, raw = call(base, "/api/logs", token=token)
    logs = decode(raw) or {}
    check("logs is schema 1", code == 200 and logs.get("schema") == 1, str(code))
    check("logs lists the planted file",
          any(item.get("name") == "helper.log" for item in logs.get("files", [])),
          str(logs.get("files")))
    # Ask for the planted file by name. This used to assert on whatever the default log
    # happened to end with, which broke as soon as the app started recording its own checks
    # there - a test that passes by accident is not a test.
    code, _headers, raw = call(base, "/api/logs?name=helper.log", token=token)
    planted = decode(raw) or {}
    check("logs returns the planted lines last",
          planted.get("lines", [])[-2:] == ["line one", "line two"],
          str(planted.get("lines")))
    check("logs reports truncation", isinstance(logs.get("truncated"), bool))
    code, _headers, _raw = call(base, "/api/logs?name=../state/secret.log",
                                token=token)
    check("logs refuses a path traversal name", code == 400, str(code))

    code, _headers, raw = call(base, "/api/config", token=token)
    shown = decode(raw) or {}
    shown_config = shown.get("config", {})
    shown_speech = shown_config.get("speech", {})
    check("config is schema 1", code == 200 and shown.get("schema") == 1, str(code))
    check("config redacts the token file path",
          shown_speech.get("token_file") is None, str(shown_speech.get("token_file")))
    check("config reports token_file_set",
          shown_speech.get("token_file_set") is True)
    check("config includes its path", shown.get("path") == str(paths.config_path()),
          str(shown.get("path")))
    check("config raw bytes carry neither token path nor token value",
          str(token_file).encode() not in raw and token_value.encode() not in raw)

    # 4. Config writes validate first.
    before = paths.config_path().read_bytes()
    invalid = {"config": {"schema": 1, "audio": {"min_rms": -1}}}
    code, _headers, raw = call(base, "/api/config", token=token, method="POST",
                               body=invalid)
    check("an invalid config is 400", code == 400, str(code))
    check("an invalid config returns an error message",
          isinstance(decode(raw), dict) and decode(raw).get("error"))
    check("an invalid config writes nothing",
          paths.config_path().read_bytes() == before)
    valid = config.load()
    valid["audio"]["min_rms"] = 0.02
    code, _headers, raw = call(base, "/api/config", token=token, method="POST",
                               body={"config": valid})
    saved = decode(raw) or {}
    check("a valid config is saved", code == 200 and isinstance(saved.get("revision"), int),
          str(saved))
    check("a valid config increments the revision", saved.get("revision") >= 1)
    on_disk = config.load()
    check("the config file holds the new value", on_disk["audio"]["min_rms"] == 0.02,
          str(on_disk["audio"]["min_rms"]))
    after = paths.config_path().read_bytes()
    call(base, "/api/config", token=token, method="POST", body=invalid)
    check("a later invalid config writes nothing",
          paths.config_path().read_bytes() == after)

    # 5. The page.
    code, headers, raw = call(base, "/", token=token)
    check("the page with a token is 200", code == 200, str(code))
    check("the page is HTML", "text/html" in header(headers, "Content-Type"))
    page = raw.decode("utf-8", "replace")
    for name in ("Checks", "Pad", "Audio", "Speech", "Logs"):
        check(f"the page names {name}", name in page)
    check("the page has no external URL",
          "http://" not in page and "https://" not in page)
    check("the page polls every 1500 ms", "1500" in page)
    check("the page has a status role", 'role="status"' in page)
    check("the page marks the current screen", "aria-current" in page)
    check("the page respects reduced motion", "prefers-reduced-motion" in page)

    # 6. A helper session plants a transcript, then the export must not leak it.
    export_session = Session(use_helper=True, helper_script=STUB,
                             helper_argv=[json.dumps({
                                 "heartbeat_interval": 0.1, "requests": 1,
                                 "late_ms": 0, "text": transcript_text})],
                             heartbeat_timeout=0.5)
    export_server, export_thread, export_base = start_server(export_session)
    try:
        export_token = export_session.token
        code, _headers, raw = call(export_base, "/api/helper/start",
                                   token=export_token, method="POST")
        check("the export helper starts", code == 200, str(code))
        seen = wait_json(export_base, export_token, "/api/events",
                         lambda data: any(event.get("event") == "sent"
                                          for event in data.get("events", [])),
                         5.0)
        check("the export helper sends a transcript",
              any(event.get("event") == "sent"
                  for event in (seen or {}).get("events", [])),
              str((seen or {}).get("events"))[-200:])
        code, headers, raw = call(export_base, "/api/export", token=export_token)
        document = decode(raw) or {}
        check("the export is 200", code == 200, str(code))
        check("the export is JSON",
              "application/json" in header(headers, "Content-Type"))
        check("the export is an attachment",
              "attachment" in header(headers, "Content-Disposition") and
              ".json" in header(headers, "Content-Disposition"),
              header(headers, "Content-Disposition"))
        check("the export is schema 1", document.get("schema") == 1)
        check("the export has the documented keys",
              all(key in document for key in
                  ("schema", "generated_at", "app", "checks", "supervisor",
                   "events", "config", "environment", "redactions")),
              str(sorted(document)))
        check("the export lists the three redactions",
              document.get("redactions") ==
              ["speech token file path", "speech token value", "transcripts"],
              str(document.get("redactions")))
        check("the export keeps event envelope fields",
              all(set(event) <= {"event", "request_id", "ts", "message"}
                  for event in document.get("events", [])),
              str(document.get("events"))[-200:])
        check("the export drops detail.transcript from checks",
              all("transcript" not in (leg.get("detail") or {})
                  for leg in document.get("checks", {}).get("legs", [])))
        check("the export leaks no token value",
              token_value.encode() not in raw)
        check("the export leaks no token file path",
              str(token_file).encode() not in raw)
        check("the export leaks no transcript text",
              transcript_text.encode() not in raw)
    finally:
        stop_server(export_server, export_thread)

    # 6b. The first-run import of the settings that predate the config move.
    legacy_dir = tmp / "legacy"
    legacy_dir.mkdir(exist_ok=True)
    legacy_game = tmp / "legacy-game" / "_forever_"
    (legacy_game / "Interface" / "AddOns").mkdir(parents=True, exist_ok=True)
    legacy_trigger = legacy_dir / "trigger.json"
    legacy_trigger.write_text(json.dumps({
        "raw_button": 9,
        "modifiers": "PADLTRIGGER",
        "token_file": str(token_file),
        "stage_dir": str(tmp / "stage"),
    }), encoding="utf-8")
    legacy_wow = legacy_dir / "wow-dir.txt"
    legacy_wow.write_text(f"{legacy_game}\n", encoding="utf-8")
    migrated_target = tmp / "migrated" / "config.json"
    result = migrate_legacy(migrated_target, legacy=[legacy_trigger, legacy_wow])
    check("the first run imports the legacy settings", result.migrated is True,
          str(result.dropped))
    migrated_on_disk = json.loads(migrated_target.read_text(encoding="utf-8"))
    check("the import fills game_dir", migrated_on_disk["game_dir"] == str(legacy_game),
          str(migrated_on_disk.get("game_dir")))
    check("the import fills the modifier",
          migrated_on_disk["modifier"]["sdl_axis"] == "PADLTRIGGER")
    check("the import fills the speech token file",
          migrated_on_disk["speech"]["token_file"] == str(token_file))
    check("the import is a real config schema 1",
          migrated_on_disk["schema"] == 1)
    before_import = migrated_target.read_bytes()
    again = migrate_legacy(migrated_target, legacy=[legacy_trigger, legacy_wow])
    check("a second run imports nothing", again.migrated is False)
    check("a second run leaves the bytes untouched",
          migrated_target.read_bytes() == before_import)
    empty_target = tmp / "nothing-to-import" / "config.json"
    empty = migrate_legacy(empty_target, legacy=[])
    check("nothing to import writes no config",
          empty.migrated is False and not empty_target.exists())
    migrated_session = Session(use_helper=False, config_path=migrated_target,
                               migration=result)
    check("a session on the imported config sees the game folder",
          migrated_session.cfg["game_dir"] == str(legacy_game),
          str(migrated_session.cfg.get("game_dir")))
    check("the export records the import",
          (migrated_session.migration or {}).get("migrated") is True)
    check("the export names the imported target",
          (migrated_session.migration or {}).get("wrote") == str(migrated_target))
    plain_session = Session(use_helper=False, config_path=tmp / "absent" / "config.json")
    check("a session with no import reports none", plain_session.migration is None)

    # 7. The kill scenario.
    kill_session = Session(use_helper=True, helper_script=STUB,
                           helper_argv=[json.dumps({
                               "heartbeat_interval": 0.1, "requests": 0})],
                           heartbeat_timeout=0.3)
    kill_server, kill_thread, kill_base = start_server(kill_session)
    pid = None
    try:
        kill_token = kill_session.token
        code, _headers, raw = call(kill_base, "/api/helper/start",
                                   token=kill_token, method="POST")
        started = decode(raw) or {}
        check("helper start is 200", code == 200, str(code))
        check("helper start returns the running state",
              started.get("state") == "running", str(started.get("state")))
        pid = started.get("helper_pid")
        check("helper start returns a pid", bool(pid), str(pid))
        green = wait_json(kill_base, kill_token, "/api/status",
                          lambda data: supervisor(data).get("health") == "green",
                          3.0)
        check("the helper becomes green",
              supervisor(green).get("health") == "green",
              str(supervisor(green).get("health")))
        if pid:
            os.kill(int(pid), 9)
            red = wait_json(kill_base, kill_token, "/api/status",
                            lambda data: supervisor(data).get("health") == "red",
                            2.0)
            check("a SIGKILLed helper is red within 2 s",
                  supervisor(red).get("health") == "red",
                  str(supervisor(red).get("health")))
            check("a SIGKILLed helper keeps last_error",
                  bool(supervisor(red).get("last_error")),
                  str(supervisor(red).get("last_error")))
        else:
            check("a SIGKILLed helper is red within 2 s", False, "no pid")
            check("a SIGKILLed helper keeps last_error", False, "no pid")
        code, _headers, raw = call(kill_base, "/api/events", token=kill_token)
        post_kill = decode(raw) or {}
        check("events still answer after the kill",
              code == 200 and post_kill.get("schema") == 1, str(code))
    finally:
        stop_server(kill_server, kill_thread)
    gone = False
    if pid:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            try:
                os.kill(int(pid), 0)
            except ProcessLookupError:
                gone = True
                break
            time.sleep(0.05)
    check("no stray child remains after the server stops", gone, str(pid))
finally:
    if main_server is not None:
        stop_server(main_server, main_thread)
    elif main_session is not None:
        main_session.shutdown()
    for name, value in saved_env.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
    shutil.rmtree(tmp, ignore_errors=True)

print("\n== /api/quit stops the server, not just answers ==")
# This exists because the first implementation answered 202 and did nothing at all: the
# handler thread hit a NameError after the response was already written, and the broad
# except turned it into silence. The lesson is encoded here, in the assertion that the
# server actually stops.
quit_session = None
quit_server = None
quit_thread = None
try:
    quit_session = Session(config_path=os.path.join(tmp, "quit-config.json"), use_helper=False)
    quit_server, quit_thread, quit_base = start_server(quit_session)
    code, _headers, raw = call(quit_base, "/api/quit", method="POST", token=quit_session.token,
                               body={})
    check("/api/quit answers 202", code == 202, str(code))
    check("/api/quit says it is stopping", (decode(raw) or {}).get("stopping") is True, str(raw[:80]))
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and quit_thread.is_alive():
        time.sleep(0.05)
    check("the serving loop ends after quit", not quit_thread.is_alive())
    check("the quit event is set for anything waiting on it", quit_session.quit_event.is_set())
    # The listening socket stays bound until server_close(), which is main's job, so ask
    # about the *loop* rather than probing a socket that is still open but unattended.
    quit_server.server_close()
    try:
        code, _headers, _raw = call(quit_base, "/api/healthz", token=quit_session.token)
        check("the port refuses once the server is closed", code != 200, str(code))
    except (urllib.error.URLError, ConnectionError, OSError) as exc:
        check("the port refuses once the server is closed", True, type(exc).__name__)
finally:
    if quit_server is not None:
        try:
            stop_server(quit_server, quit_thread)
        except Exception:
            pass
    elif quit_session is not None:
        quit_session.shutdown()

print("\n== a captured gesture is written to the config ==")
cap_session = Session(config_path=os.path.join(tmp, "cap-config.json"), use_helper=False)
capture = {"ok": True, "sdl_button": "BACK", "sdl_axis": "TRIGGER_RIGHT",
           "pad_guid": "guid-1234", "captured_at": "2026-11-24T18:30:00Z"}
written = cap_session.apply_capture(capture)
check("apply_capture reports the trigger", (written or {}).get("sdl_button") == "BACK", str(written))
saved = cap_session.cfg
check("the trigger is in the config", (saved.get("trigger") or {}).get("sdl_button") == "BACK",
      str(saved.get("trigger")))
check("the modifier is the other half of the gesture",
      (saved.get("modifier") or {}).get("sdl_axis") == "TRIGGER_RIGHT",
      str(saved.get("modifier")))
check("the pad is recorded too", (saved.get("trigger") or {}).get("pad_guid") == "guid-1234")
reloaded = config.load(cap_session.config_path)
check("it survives a reload from disk",
      (reloaded.get("trigger") or {}).get("sdl_button") == "BACK", str(reloaded.get("trigger")))
check("a failed capture changes nothing",
      cap_session.apply_capture({"ok": False, "reason": "nope"}) is None)

print()
if failures:
    print(f"FAILED: {len(failures)} -> {failures}")
    sys.exit(1)
print("all checks passed")
