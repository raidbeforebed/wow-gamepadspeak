#!/usr/bin/env python3
"""Drive the real engine end to end with the desktop libraries stubbed.

This container cannot run the engine for real: there is no pygame for 3.13, no
libportaudio2 and no X session. What this does instead is import the actual
``helper/gamepadspeak_engine.py`` with pygame, sounddevice and the two desktop calls
replaced by scripted fakes, run its real ``main()`` against the real configuration and
the real protocol emitter, and read the lines it writes on stdout.

That proves the engine's side of the JSONL contract headlessly: event order, envelope
fields, request ids, cancel, shutdown, fatal config errors and gesture capture. It does
not prove the hardware path. The pad, the microphone, the keyboard and the speech
service are fakes here, and the real behaviour is checked by running the script on the PC.

Three things are deliberately not faked: ``gamepadspeak.core.config`` and
``gamepadspeak.core.protocol`` are the real modules (so an engine that drifts from the
schema or the wire format fails here), and ``main()`` is the real entry point, argparse
included, so "``--events`` is off by default" is tested as behaviour.
"""
import argparse
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HELPER_DIR = ROOT / "helper"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HELPER_DIR))

failures = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}{(': ' + detail) if detail else ''}")
    if not ok:
        failures.append(name)


# --- the desktop libraries, scripted -------------------------------------
class _AnyAttr:
    def __getattr__(self, item):
        return object()


class _InputStream:
    """A microphone that produces a loud signal, so the silence gate lets it through."""

    def __init__(self, samplerate=16000, channels=1, dtype="float32", device=None,
                 blocksize=1024, callback=None):
        self.samplerate = samplerate
        self.device = device
        self._callback = callback
        self._stop = threading.Event()

    def start(self):
        import numpy as np

        def pump():
            while not self._stop.is_set():
                block = (0.3 * np.sin(np.arange(1024) * 0.05)).astype("float32")[:, None]
                if self._callback is not None:
                    self._callback(block, 1024, None, None)
                time.sleep(0.02)

        threading.Thread(target=pump, daemon=True).start()

    def stop(self):
        self._stop.set()

    def close(self):
        self._stop.set()


def _stub(name, **attrs):
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    sys.modules[name] = module
    return module


FAKE_EVENTS = []          # scripted pygame event queue, drained by the engine

pygame = _stub("pygame")
pygame.version = types.SimpleNamespace(ver="2.5.0-stub")
pygame.get_sdl_version = lambda: (2, 30, 0)
pygame.CONTROLLERDEVICEADDED = 1
pygame.CONTROLLERDEVICEREMOVED = 2
pygame.JOYDEVICEADDED = 3
pygame.JOYBUTTONDOWN = 4
pygame.CONTROLLERBUTTONDOWN = 5
pygame.CONTROLLERBUTTONUP = 6
pygame.CONTROLLERAXISMOTION = 7
pygame.JOYAXISMOTION = 8
pygame.init = lambda: None
pygame.event = types.SimpleNamespace(
    get=lambda *a: FAKE_EVENTS[:] and [FAKE_EVENTS.pop(0)], pump=lambda: None)
pygame.joystick = types.SimpleNamespace(Joystick=lambda i: _AnyAttr(), init=lambda: None)
pygame.time = types.SimpleNamespace(wait=lambda *a: None)
_sdl2 = _stub("pygame._sdl2")
_sdl2.controller = types.SimpleNamespace(is_controller=lambda i: False,
                                         Controller=lambda i: _AnyAttr(),
                                         get_count=lambda: 0, init=lambda: None)
pygame._sdl2 = _sdl2
_stub("sounddevice", InputStream=_InputStream,
      query_devices=lambda **k: {"name": "stub mic"},
      sleep=lambda *a: None, play=lambda *a, **k: None,
      default=types.SimpleNamespace(device=(0, 0)))

import gamepadspeak_engine as E  # noqa: E402
import desktop_x11 as desktop  # noqa: E402
from gamepadspeak.core import protocol as wire  # noqa: E402

# The engine's human log goes to stderr from here on, so stdout is the protocol stream
# exactly as a supervisor spawned with --events would see it.
E._log_stream = sys.stderr

TMP = Path(tempfile.mkdtemp(prefix="gps-protocol-"))
os.environ["GAMEPADSPEAK_STATE_DIR"] = str(TMP / "state")

# --- the keyboard and the focus check, scripted ---------------------------
DELIVERED = []
FOCUSED = {"value": True}


def fake_deliver(self, text, open_key="ENTER", close_key="Escape", close_command=None,
                 close_delay=0.15, close_type_delay=0.002):
    DELIVERED.append(text)
    return True


def fake_type_text(self, text, delay=None):
    DELIVERED.append(text)
    return True


def fake_frontmost():
    return FOCUSED["value"]


E.Injector.deliver = fake_deliver
E.Injector.type_text = fake_type_text
E.wow_is_frontmost = fake_frontmost


def write_config(valid=True, **overrides):
    from gamepadspeak.core import config

    if not valid:
        path = TMP / "broken.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        return path
    cfg = json.loads(json.dumps(config.DEFAULT_CONFIG))
    cfg["game_dir"] = str(TMP / "_forever_")
    cfg["speech"]["url"] = "http://127.0.0.1:9130"
    cfg["speech"]["token_file"] = str(TMP / "token.txt")
    cfg["speech"]["stage_dir"] = str(TMP / "stage")
    cfg["trigger"]["raw_button"] = 6
    cfg["audio"]["min_rms"] = 0.002
    for dotted, value in overrides.items():
        node = cfg
        parts = dotted.split(".")
        for part in parts[:-1]:
            node = node[part]
        node[parts[-1]] = value
    path = TMP / f"config-{abs(hash(json.dumps(cfg, sort_keys=True))) % 10**6}.json"
    config.save(cfg, path)
    return path


def run_engine(argv, stdin_lines=(), timeout=20.0):
    """Run the engine's real main() in this process and collect stdout, stderr, code.

    stdin is a real pipe so the CommandReader is exercised as written, and every run is
    bounded by ``timeout``: an engine that will not stop is made to stop, and the checks
    that follow then fail loudly instead of hanging the suite.
    """
    out, err = io.StringIO(), io.StringIO()
    real = sys.stdout, sys.stderr, sys.stdin, E.EMITTER, E.EXIT_AFTER_READY
    real_log_stream = E._log_stream
    read_fd, write_fd = os.pipe()
    sys.stdout, sys.stderr = out, err
    E._log_stream = err
    sys.stdin = os.fdopen(read_fd, "r", encoding="utf-8", buffering=1)
    E.EMITTER = None
    E.EXIT_AFTER_READY = 0.0
    code = 0
    coordinator_holder = {}
    expired = threading.Event()

    def feed():
        try:
            for line in stdin_lines:
                if isinstance(line, (int, float)):
                    time.sleep(float(line))
                    continue
                if isinstance(line, dict):
                    os.write(write_fd, (json.dumps(line) + "\n").encode("utf-8"))
                    continue
                line(coordinator_holder)
        except OSError:
            pass
        finally:
            try:
                os.close(write_fd)
            except OSError:
                pass

    real_coordinator = E.Coordinator

    class _Coordinator(real_coordinator):
        def __init__(self, args):
            super().__init__(args)
            coordinator_holder["self"] = self

    E.Coordinator = _Coordinator

    def kill_on_expiry():
        if not expired.wait(timeout):
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                live = coordinator_holder.get("self")
                if live is None:
                    time.sleep(0.05)
                    continue
                live._stopping = True
                break

    # main() looks the Coordinator name up at call time, so patching the class is enough;
    # the wrapper exists only to hand the live object to ``feed``.
    threading.Thread(target=feed, daemon=True).start()
    threading.Thread(target=kill_on_expiry, daemon=True).start()
    sys.argv = list(argv)
    try:
        E.main()
    except SystemExit as exc:
        code = int(exc.code or 0)
    finally:
        expired.set()
        E.Coordinator = real_coordinator
        sys.stdout, sys.stderr, sys.stdin, E.EMITTER, E.EXIT_AFTER_READY = real
        E._log_stream = real_log_stream
        try:
            os.close(write_fd)
        except OSError:
            pass
    return out.getvalue(), err.getvalue(), code


def events(text):
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def base(config_path, *extra):
    return [str(HELPER_DIR / "gamepadspeak_engine.py"), "--wow-dir",
            str(TMP / "_forever_"), "--config", str(config_path), *extra]


class GateStub:
    """Stands in for the transcriber: the service is not reachable from this box."""

    def __init__(self, accepted=False, text=""):
        self.accepted = accepted
        self.text = text

    def transcribe_checked(self, audio, rate):
        return E.silence.GateResult(self.accepted, "ok" if self.accepted else "silence",
                                    "" if self.accepted else "That looked like silence",
                                    self.text, 0.05, 1.4, {"posted": self.accepted})


try:
    # --- 1: --events speaks the protocol, in order -----------------------
    print("== --events: starting, ready, heartbeat, shutdown ==")
    cfg_path = write_config()
    real_engine_transcriber = E.EngineTranscriber
    E.EngineTranscriber = lambda *a, **k: GateStub()
    try:
        stdout, stderr, code = run_engine(
            base(cfg_path, "--events", "--heartbeat-interval", "0.1"),
            stdin_lines=[0.7, {"v": 1, "cmd": "shutdown"}],
        )
    finally:
        E.EngineTranscriber = real_engine_transcriber
    seen = events(stdout)
    names = [event["event"] for event in seen]
    check("a shutdown command makes the engine exit 0", code == 0, str(code))
    check("every stdout line is a JSON object", len(seen) == len(
        [line for line in stdout.splitlines() if line.strip()]))
    check("starting comes first", names[:1] == ["starting"], str(names[:3]))
    # A heartbeat may land between starting and ready: both are sent as soon as the
    # process is up, and the order between them carries no meaning.
    check("ready comes after starting", "ready" in names[1:], str(names[:4]))
    ready = seen[names.index("ready")]
    check("heartbeats are sent", names.count("heartbeat") >= 2, str(names))
    check("every event carries v, event, request_id, config_revision, ts",
          all({"v", "event", "request_id", "config_revision", "ts"} <= set(event)
              for event in seen))
    check("every event is protocol version 1", all(event["v"] == 1 for event in seen))
    check("ready carries the engine pid",
          isinstance(ready.get("pid"), int) and ready["pid"] > 0, str(ready.get("pid")))
    check("ready carries the configured trigger",
          ready.get("trigger") == "raw button 6", str(ready.get("trigger")))
    check("config_revision is a stable non-zero integer",
          isinstance(ready["config_revision"], int) and ready["config_revision"] > 0,
          str(ready["config_revision"]))
    check("the human log went to stderr, not stdout",
          "Settings:" in stderr and "Settings:" not in stdout, stderr[:60])
    check("no human line appears on the protocol stream",
          all(line.lstrip().startswith("{") for line in stdout.splitlines()))

    # --- 2: the revision tracks the file --------------------------------
    again_out, _err, _code = run_engine(
        base(cfg_path, "--events", "--heartbeat-interval", "5"),
        stdin_lines=[0.4, {"v": 1, "cmd": "shutdown"}])
    again_ready = [e for e in events(again_out) if e["event"] == "ready"][0]
    again = again_ready["config_revision"]
    check("the same config gives the same revision", again == ready["config_revision"],
          f"{again} vs {ready['config_revision']}")
    other_path = write_config(**{"audio.min_rms": 0.02})
    E.EngineTranscriber = lambda *a, **k: GateStub()
    try:
        other_out, _err, _code = run_engine(
            base(other_path, "--events", "--heartbeat-interval", "5"),
            stdin_lines=[0.4, {"v": 1, "cmd": "shutdown"}])
    finally:
        E.EngineTranscriber = real_engine_transcriber
    other_ready = [e for e in events(other_out) if e["event"] == "ready"][0]
    check("a changed config gives a different revision",
          other_ready["config_revision"] != again, str(other_ready["config_revision"]))

    # --- 3: a broken config is fatal, not a restart loop ----------------
    print("\n== a broken --config is one fatal error and exit 3 ==")
    broken = write_config(valid=False)
    stdout, stderr, code = run_engine(base(broken, "--events"), stdin_lines=[0.3])
    seen = events(stdout)
    names = [event["event"] for event in seen]
    check("a broken config exits with the fatal code", code == wire.FATAL_EXIT_CODE,
          str(code))
    check("the error is a protocol event", "error" in names, str(names))
    error = next(event for event in seen if event["event"] == "error")
    check("the error is marked fatal", error.get("detail", {}).get("fatal") is True,
          json.dumps(error.get("detail")))
    check("the error is a sentence a person can act on",
          len(error.get("message", "")) > 40 and error["message"].endswith("."),
          error.get("message", ""))
    check("no ready is sent for a broken config", "ready" not in names, str(names))

    # --- 4: a real press runs the whole chain, inside main() ------------
    print("\n== a pad press runs recording, transcribing, inserting, sent ==")
    cfg_path = write_config(**{"audio.min_rms": 0.0})
    DELIVERED.clear()
    FOCUSED["value"] = True
    E.EngineTranscriber = lambda *a, **k: GateStub(accepted=True, text="inc two mobs")

    def press(holder):
        # Two presses of the configured trigger: one starts the clip, the next one ends
        # it. This is the same path a real button takes, through the watcher's callback.
        coordinator = holder["self"]
        coordinator.on_trigger()
        time.sleep(0.25)
        coordinator.on_trigger()

    try:
        stdout, stderr, code = run_engine(
            base(cfg_path, "--events", "--heartbeat-interval", "0.2"),
            stdin_lines=[0.4, press, 0.8, {"v": 1, "cmd": "shutdown"}],
        )
    finally:
        E.EngineTranscriber = real_engine_transcriber

    chain = [event["event"] for event in events(stdout)]
    check("a press produces the whole chain in order",
          [name for name in chain if name not in ("starting", "heartbeat", "ready")]
          == ["recording", "transcribing", "inserting", "sent"], str(chain))
    check("the engine exited 0 after the shutdown", code == 0, str(code))
    chain_events = [event for event in events(stdout)
                    if event["event"] in ("recording", "transcribing", "inserting", "sent")]
    ids = {event.get("request_id") for event in chain_events}
    check("every event in one attempt carries the same request id",
          len(ids) == 1 and None not in ids, str(ids))
    sent = next((event for event in chain_events if event["event"] == "sent"), {})
    check("the sent event carries the transcript", sent.get("text") == "inc two mobs",
          str(sent.get("text")))
    check("the transcript was typed exactly once", DELIVERED == ["inc two mobs"],
          str(DELIVERED))

    # --- 4b: a silence clip is reported and types nothing ---------------
    print("\n== a silence clip types nothing and says so ==")
    DELIVERED.clear()
    E.EngineTranscriber = lambda *a, **k: GateStub()
    try:
        stdout, _stderr, _code = run_engine(
            base(cfg_path, "--events", "--heartbeat-interval", "5"),
            stdin_lines=[0.4, press, 0.6, {"v": 1, "cmd": "shutdown"}])
    finally:
        E.EngineTranscriber = real_engine_transcriber
    silence_names = [event["event"] for event in events(stdout)]
    check("a rejected clip never reaches inserting or sent",
          "inserting" not in silence_names and "sent" not in silence_names,
          str(silence_names))
    check("a rejected clip types nothing", DELIVERED == [], str(DELIVERED))
    silence_error = next((event for event in events(stdout)
                          if event["event"] == "error"), {})
    check("the error says it looked like silence",
          silence_error.get("message") == "That looked like silence",
          str(silence_error.get("message")))

    # --- 4c: the game not being focused stops the typing ----------------
    print("\n== a transcript is not typed into another application ==")
    DELIVERED.clear()
    FOCUSED["value"] = False
    E.EngineTranscriber = lambda *a, **k: GateStub(accepted=True, text="inc two mobs")
    try:
        stdout, _stderr, _code = run_engine(
            base(cfg_path, "--events", "--heartbeat-interval", "5"),
            stdin_lines=[0.4, press, 0.6, {"v": 1, "cmd": "shutdown"}])
    finally:
        E.EngineTranscriber = real_engine_transcriber
        FOCUSED["value"] = True
    focus_names = [event["event"] for event in events(stdout)]
    check("an unfocused game means nothing is typed", DELIVERED == [], str(DELIVERED))
    check("an unfocused game is reported, not silently dropped",
          "error" in focus_names and "sent" not in focus_names, str(focus_names))

    # --- 5: cancel during the transcription drops the text --------------
    print("\n== a cancel while transcribing discards the transcript ==")
    out = io.StringIO()
    E.EMITTER = wire.Emitter(out, human=io.StringIO())
    block = threading.Event()

    class _BlockingTranscriber(GateStub):
        """Holds the finalising thread inside the transcription call, like the real one."""

        def transcribe_checked(self, audio, rate):
            block.wait(5)
            return E.silence.GateResult(True, "ok", "", "inc two mobs", 0.05, 1.4,
                                        {"posted": True})

    args = argparse.Namespace(
        wow_dir=str(TMP / "_forever_"), button=None, modifiers=None, raw_button=6,
        language="en", stt_url="http://127.0.0.1:9130", stt_token=str(TMP / "t"),
        stt_stage=str(TMP / "s"), stt_timeout=1.0, input_device=None, min_rms=0.0,
        close_command="none", close_delay=0.15, close_type_delay=0.02, close_key="Escape",
        silent=True, open_key="ENTER", max_seconds=60, any_app=False, events=True,
        config=str(cfg_path), heartbeat_interval=0.2, exit_after_ready=0.0,
        reload_seconds=2.0,
    )
    DELIVERED.clear()
    FOCUSED["value"] = True
    try:
        coordinator = E.Coordinator(args)
        # run() would build this; a Coordinator driven by hand has to be handed one, or
        # the clip never reaches a transcription call at all.
        coordinator.transcriber = _BlockingTranscriber()
        coordinator.begin_recording()
        time.sleep(0.1)
        coordinator.end_recording()
        rid = coordinator._request_id
        coordinator.handle_command("cancel", {"v": 1, "cmd": "cancel", "request_id": rid})
        block.set()
        deadline = time.monotonic() + 5.0
        while coordinator.state != E.Coordinator.IDLE and time.monotonic() < deadline:
            time.sleep(0.02)
    finally:
        block.set()
        E.EMITTER = None
    cancelled = events(out.getvalue())
    cancelled_names = [event["event"] for event in cancelled]
    check("a cancelled attempt emits cancelled", "cancelled" in cancelled_names,
          str(cancelled_names))
    check("a cancelled attempt never emits sent or inserting",
          "sent" not in cancelled_names and "inserting" not in cancelled_names,
          str(cancelled_names))
    check("a cancelled attempt types nothing", DELIVERED == [], str(DELIVERED))

    # --- 5b: cancel while recording discards the clip -------------------
    print("\n== a cancel while recording throws the clip away ==")
    out = io.StringIO()
    E.EMITTER = wire.Emitter(out, human=io.StringIO())
    DELIVERED.clear()
    try:
        coordinator = E.Coordinator(args)
        coordinator.transcriber = GateStub(accepted=True, text="never")
        coordinator.begin_recording()
        time.sleep(0.05)
        coordinator.handle_command("cancel", {"v": 1, "cmd": "cancel"})
        state_after = coordinator.state
        time.sleep(0.2)
    finally:
        E.EMITTER = None
    recording_cancelled = [event["event"] for event in events(out.getvalue())]
    check("cancelling a recording returns to idle", state_after == E.Coordinator.IDLE,
          state_after)
    check("cancelling a recording emits cancelled", "cancelled" in recording_cancelled,
          str(recording_cancelled))
    check("cancelling a recording never transcribes",
          "transcribing" not in recording_cancelled, str(recording_cancelled))
    check("cancelling a recording types nothing", DELIVERED == [], str(DELIVERED))

    # --- 6: capture_start answers with pad_captured ---------------------
    print("\n== capture_start is answered with pad_captured ==")
    out = io.StringIO()
    E.EMITTER = wire.Emitter(out, human=io.StringIO())
    try:
        coordinator = E.Coordinator(args)
        coordinator.handle_command("capture_start", {"v": 1, "cmd": "capture_start",
                                                     "window_ms": 500})
        check("capture_start opens a capture", coordinator._capture is not None)
        button = types.SimpleNamespace(type=pygame.CONTROLLERBUTTONDOWN, button=6)
        axis = types.SimpleNamespace(type=pygame.CONTROLLERAXISMOTION, axis=5, value=30000)
        coordinator._capture_tick(button)
        coordinator._capture_tick(axis)
        captured = events(out.getvalue())
        check("pad_captured is emitted", [e["event"] for e in captured] == ["pad_captured"],
              str([e["event"] for e in captured]))
        capture = captured[0].get("capture", {})
        check("the capture names the SDL button", capture.get("sdl_button") == "START",
              str(capture.get("sdl_button")))
        check("the capture names the SDL axis", capture.get("sdl_axis") == "TRIGGERRIGHT",
              str(capture.get("sdl_axis")))
        check("the capture is marked ok", capture.get("ok") is True, str(capture.get("ok")))
        check("a capture does not start a recording",
              coordinator.state == E.Coordinator.IDLE, coordinator.state)
        check("the capture window is closed after answering",
              coordinator._capture is None, str(coordinator._capture))
    finally:
        E.EMITTER = None

    print("\n== cancel_capture forgets the window without answering ==")
    out = io.StringIO()
    E.EMITTER = wire.Emitter(out, human=io.StringIO())
    try:
        coordinator = E.Coordinator(args)
        coordinator.handle_command("capture_start", {"v": 1, "cmd": "capture_start"})
        coordinator.handle_command("cancel_capture", {"v": 1, "cmd": "cancel_capture"})
        coordinator._capture_tick(types.SimpleNamespace(type=pygame.CONTROLLERBUTTONDOWN,
                                                        button=6))
        check("a cancelled capture emits nothing", events(out.getvalue()) == [],
              str(events(out.getvalue())))
    finally:
        E.EMITTER = None

    # --- 7: without --events, no protocol anything ----------------------
    print("\n== without --events main() prints only the human log ==")
    E.EngineTranscriber = lambda *a, **k: GateStub()
    try:
        stdout, stderr, code = run_engine(base(cfg_path), stdin_lines=[0.5])
    finally:
        E.EngineTranscriber = real_engine_transcriber
    check("no JSON is printed without the flag", "{" not in stdout, stdout[:80])
    check("the human log is still printed", stderr.lstrip().startswith("["), stderr[:60])
    check("the log looks like it always did", "Settings:" in stderr, stderr[:80])
finally:
    shutil.rmtree(TMP, ignore_errors=True)

print()
if failures:
    print(f"FAILED: {len(failures)} -> {failures}")
    sys.exit(1)
print("all checks passed")
