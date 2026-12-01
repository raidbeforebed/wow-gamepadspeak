#!/usr/bin/env python3
"""Speech verification: a real generated clip, a real route, loud failures."""
import json
import os
import secrets
import shutil
import socket
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from gamepadspeak.core import speech  # noqa: E402

failures = []
skips = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}{(': ' + detail) if detail else ''}")
    if not ok:
        failures.append(name)


def skip(name, why):
    print(f"[SKIP] {name}: {why}")
    skips.append(name)


GOOD_TEXT = "INC, two mobs on the left; wait for me to drink!"
HALLUCINATION = "Thank you for watching."


class FakeSpeech(BaseHTTPRequestHandler):
    token = ""
    mode = "good"
    seen_path = None
    path_existed = False

    def log_message(self, *args):
        return None

    def _json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _auth(self):
        if self.headers.get("X-Auth-Token") != self.token:
            body = b"bad token"
            self.send_response(401)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return False
        return True

    def do_GET(self):
        if self.path == "/health":
            self._json(200, {"auth_required": True, "model_loaded": True,
                             "allow_roots": []})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        if not self._auth():
            return
        if self.path == "/load":
            self._json(200, {"loaded": True})
            return
        if self.path == "/transcribe":
            payload = json.loads(raw or b"{}")
            FakeSpeech.seen_path = payload.get("path")
            FakeSpeech.path_existed = bool(FakeSpeech.seen_path and
                                           Path(FakeSpeech.seen_path).is_file())
            text = HALLUCINATION if FakeSpeech.mode == "hallucination" else GOOD_TEXT
            self._json(200, {"segments": [{"start": 0.0, "end": 1.0, "text": text}]})
            return
        self._json(404, {"error": "not found"})


def start_server(token, mode="good"):
    FakeSpeech.token = token
    FakeSpeech.mode = mode
    FakeSpeech.seen_path = None
    FakeSpeech.path_existed = False
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeSpeech)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def free_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


check("a missing leading word still matches at 60%",
      speech._matches("inc, two mobs on the left, wait for me to drink",
                      "Two mobs on the left, wait for me to drink"))
check("extra words between matches still match",
      speech._matches("inc two mobs", "well inc then two then mobs"))
check("reordered words do not match",
      not speech._matches("inc two mobs on the left",
                          "left the on mobs two inc"))
check("a hallucination does not match",
      not speech._matches(speech.DEFAULT_PHRASE, HALLUCINATION))
check("an empty expected phrase never matches", not speech._matches("", "anything"))

if not (shutil.which("espeak-ng") and shutil.which("ffmpeg")):
    skip("speech clip route", "espeak-ng and ffmpeg are required")
else:
    tmp = Path(tempfile.mkdtemp(prefix="gps-speech-test-"))
    token = secrets.token_hex(32)
    token_file = tmp / "token.txt"
    token_file.write_text(token + "\n")
    try:
        server = start_server(token)
        url = f"http://127.0.0.1:{server.server_address[1]}"
        cfg = {"speech": {"url": url, "token_file": str(token_file),
                          "stage_dir": str(tmp / "stage"), "language": "en"}}
        result = speech.verify(cfg, timeout=30)
        check("a real spoken clip is verified", result.stage == "verified" and result.ok,
              result.message)
        check("the transcript is returned", bool(result.detail.get("transcript")))
        check("the expected phrase is returned", result.detail.get("expected") ==
              speech.DEFAULT_PHRASE)
        check("the staged file existed when posted", FakeSpeech.path_existed is True)
        check("the service saw a .wav path",
              bool(FakeSpeech.seen_path and FakeSpeech.seen_path.endswith(".wav")))
        check("the token was present but never returned",
              result.detail.get("token_present") is True and
              token not in json.dumps(result.detail))
        check("the staged clip is cleaned up",
              not list((tmp / "stage").glob("gps-verify-*.wav")))

        server.shutdown()
        server.server_close()

        hallucination = start_server(token, "hallucination")
        cfg["speech"]["url"] = f"http://127.0.0.1:{hallucination.server_address[1]}"
        result = speech.verify(cfg, timeout=30)
        check("a hallucinated sentence is not verified",
              result.stage == "failed" and result.ok is False, result.message)
        check("the hallucinated transcript is exposed",
              result.detail.get("transcript") == HALLUCINATION)
        check("the hallucination failure is explained",
              "hallucinating" in result.message)
        hallucination.shutdown()
        hallucination.server_close()

        bad_token = tmp / "bad-token.txt"
        bad_token.write_text("not-the-service-token\n")
        auth = start_server(token)
        cfg["speech"]["url"] = f"http://127.0.0.1:{auth.server_address[1]}"
        cfg["speech"]["token_file"] = str(bad_token)
        result = speech.verify(cfg, timeout=30)
        check("a rejected token fails at warming",
              result.stage == "warming" and result.ok is False, result.stage)
        check("the raw rejection body is carried",
              "bad token" in (result.detail.get("error_body") or ""))
        check("the bad token itself is never echoed",
              "not-the-service-token" not in json.dumps(result.detail))
        auth.shutdown()
        auth.server_close()

        dead = free_port()
        cfg["speech"]["url"] = f"http://127.0.0.1:{dead}"
        cfg["speech"]["token_file"] = str(token_file)
        result = speech.verify(cfg, timeout=2)
        check("a dead endpoint fails at reachable",
              result.stage == "unreachable" and result.ok is False, result.stage)
        check("an unreachable failure says so", "Cannot reach" in result.message)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    live_url = os.environ.get("GPS_TEST_STT_URL")
    live_token = os.environ.get("GPS_TEST_TOKEN")
    if not live_token:
        trigger = ROOT / "local" / "trigger.json"
        try:
            live_token = json.loads(trigger.read_text()).get("token_file")
        except (OSError, ValueError):
            live_token = None
    if not live_url:
        skip("live speech endpoint", "GPS_TEST_STT_URL is not set")
    elif not live_token or not Path(live_token).is_file():
        skip("live speech endpoint", "GPS_TEST_TOKEN is not a readable token file")
    else:
        stage_service = os.environ.get("GPS_TEST_STAGE_SERVICE")
        stage_local = os.environ.get("GPS_TEST_STAGE_LOCAL")
        if not stage_service and not stage_local:
            # A shared directory both machines can name. Nothing here is specific to one
            # install: whoever runs the live suite sets GPS_TEST_STAGE_SERVICE and
            # GPS_TEST_STAGE_LOCAL, and without them the suite skips instead of guessing.
            skip("live speech endpoint",
                 "set GPS_TEST_STAGE_SERVICE and GPS_TEST_STAGE_LOCAL for the staged clip")
        cfg = {"speech": {
            "url": live_url,
            "token_file": live_token,
            "stage_dir": stage_service,
            "write_dir": stage_local,
            "language": "en",
        }}
        live_health = speech.health(cfg, timeout=3)
        if not live_health.ok:
            skip("live speech endpoint", live_health.message)
        else:
            result = speech.verify(cfg, timeout=120)
            check("the live service transcribes a real clip", result.ok, result.message)

print()
if failures:
    print(f"FAILED: {len(failures)} -> {failures}")
    sys.exit(1)
print(f"all checks passed ({len(skips)} skipped)")
